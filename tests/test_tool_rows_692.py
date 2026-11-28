"""DREAM-692: the tool search remembers one vector per tool line, per pinned model, so a tool list that differs from an
earlier one embeds only what is new, and a build that was cut off keeps what it had done. Model-free: a stand-in
model that records which lines it was asked to embed."""
import hashlib
import json
import math
import os

import numpy as np
import pytest

from dream.core import tool_retrieval
from dream.core.tool_retrieval import INDEX_SUFFIX, KEY_BYTES, ROWS_PREFIX, ToolRetriever

WIDTH = 4


def vector(name, text):
    """A unit vector that depends on the line, as a real model's does."""
    seed = hashlib.sha256((name + '|' + text).encode()).digest()
    raw = np.array([seed[i] + 1.0 for i in range(WIDTH)], dtype='float64')
    return (raw / math.sqrt(float(raw @ raw))).astype('float32')


class Model:
    fingerprint = 'fixture-model'
    persistent_index = True
    index_width = WIDTH

    def __init__(self):
        self.asked = []                     # the tool names of each batch sent to the model

    def embed_documents(self, texts, *, titles):
        self.asked.append(list(titles))
        return np.stack([vector(title, text) for title, text in zip(titles, texts)])

    def embed_query(self, text):
        return vector('edit', 'd')

    @property
    def lines(self):
        return [name for batch in self.asked for name in batch]


def catalog(*names, description='d'):
    from dream.core.tool_one_liners import ONE_LINERS
    assert not set(names) & set(ONE_LINERS), 'a name with a written one-liner would ignore `description`'
    return [{'function': {'name': name, 'description': description}} for name in names]


def rows_files(folder):
    return sorted(folder.glob(ROWS_PREFIX + '*' + INDEX_SUFFIX))


def kept(folder):
    """The line keys a rows file holds, in its order (least recently used first)."""
    path, = rows_files(folder)
    head, _, payload = path.read_bytes().partition(b'\n')
    count = json.loads(head)['rows']
    assert len(payload) == count * (KEY_BYTES + WIDTH * 4)
    return [payload[i * KEY_BYTES:(i + 1) * KEY_BYTES] for i in range(count)]


def key(name, text='d'):
    return hashlib.sha256(json.dumps((name, text)).encode()).digest()[:KEY_BYTES]


def ranked(folder, tools, model):
    return [s['function']['name'] for s in ToolRetriever(index_dir=folder).rank(tools, 'change text', model, limit=99)]


def test_a_tool_list_that_differs_by_one_tool_embeds_only_that_tool(tmp_path):
    model = Model()
    assert ranked(tmp_path, catalog('edit', 'read'), model)[0] == 'edit'
    assert model.lines == ['edit', 'read'] and kept(tmp_path) == [key('edit'), key('read')]
    another = Model()                                                  # a new conversation, with one more tool
    assert set(ranked(tmp_path, catalog('edit', 'read', 'probe_g'), another)) == {'edit', 'read', 'probe_g'}
    assert another.lines == ['probe_g']
    fewer = Model()                                                    # and one with fewer: nothing to embed at all
    assert ranked(tmp_path, catalog('read', 'probe_g'), fewer) and fewer.lines == []
    assert kept(tmp_path) == [key('edit'), key('read'), key('probe_g')]   # nothing new, so the file was not rewritten


def test_a_changed_one_liner_embeds_that_one_line(tmp_path):
    ranked(tmp_path, catalog('edit', 'read', 'probe_g'), Model())
    changed = catalog('edit', 'read') + catalog('probe_g', description='search file contents')
    model = Model()
    assert ranked(tmp_path, changed, model) and model.lines == ['probe_g']
    assert kept(tmp_path)[-1] == key('probe_g', 'search file contents') and len(kept(tmp_path)) == 4


def test_what_the_rows_give_is_exactly_what_the_model_would(tmp_path):
    tools = catalog('edit', 'read', 'probe_g', 'probe_w', 'probe_b')
    plain = [s['function']['name'] for s in ToolRetriever().rank(tools, 'change text', Model(), limit=99)]
    ranked(tmp_path, catalog('probe_b', 'probe_g'), Model())                 # some lines known, in another order
    model = Model()
    assert ranked(tmp_path, tools, model) == plain and sorted(model.lines) == ['edit', 'probe_w', 'read']
    again = Model()
    for index in tmp_path.glob(tool_retrieval.INDEX_PREFIX + '*'):     # the catalogue's own file gone: rows alone
        index.unlink()
    assert ranked(tmp_path, tools, again) == plain and again.lines == []


def test_a_build_that_is_cut_off_keeps_what_it_had_done(tmp_path):
    names = [f'tool{n:02d}' for n in range(40)]                        # three batches of sixteen at most

    class StopsAfterOneBatch(Model):
        def embed_documents(self, texts, *, titles):
            vectors = super().embed_documents(texts, titles=titles)
            tool_retrieval._STOP.set()                                 # Dream is closing
            return vectors

    first = StopsAfterOneBatch()
    assert ToolRetriever(index_dir=tmp_path).rank(catalog(*names), 'change text', first) is None
    assert first.lines == names[:16] and kept(tmp_path) == [key(name) for name in names[:16]]
    assert not list(tmp_path.glob(tool_retrieval.INDEX_PREFIX + '*'))   # no index of a catalogue that was never whole
    tool_retrieval._STOP.clear()                                       # the next start
    later = Model()
    assert len(ranked(tmp_path, catalog(*names), later)) == 40
    assert later.lines == names[16:] and len(later.asked) == 2          # only the rest


def test_a_bad_rows_file_is_ignored_and_embedded_again(tmp_path):
    ranked(tmp_path, catalog('edit', 'read'), Model())
    saved, = rows_files(tmp_path)
    good = saved.read_bytes()
    head, _, payload = good.partition(b'\n')
    header = json.loads(head)

    def packed(body, **lies):
        return json.dumps({**header, 'sha256': hashlib.sha256(body).hexdigest(), **lies}).encode() + b'\n' + body

    nan = payload[:2 * KEY_BYTES] + np.array([[np.nan] * WIDTH, [0, 0, 0, 1]], dtype='<f4').tobytes()
    flat = payload[:2 * KEY_BYTES] + np.zeros((2, WIDTH), dtype='<f4').tobytes()
    twice = payload[:KEY_BYTES] * 2 + payload[2 * KEY_BYTES:]
    damages = [b'', b'not rows', good[:len(good) // 2], good + b'x', packed(payload, rows=3), packed(payload, width=5),
               packed(payload, sha256='0' * 64), packed(payload, name=ROWS_PREFIX + '0' * 40 + INDEX_SUFFIX),
               packed(nan), packed(flat), packed(twice), packed(payload, rows=1 << 40), b'{' * 300 + b'\n' + payload]
    for damage in damages:
        for index in tmp_path.glob(tool_retrieval.INDEX_PREFIX + '*'):
            index.unlink()                                             # only the rows could spare the model
        saved.write_bytes(damage)
        model = Model()
        assert ranked(tmp_path, catalog('edit', 'read'), model)[0] == 'edit'
        assert model.lines == ['edit', 'read'], damage[:24]
        assert saved.read_bytes() == good and not list(tmp_path.glob('*.tmp'))


def test_a_link_or_a_pipe_in_the_rows_place_is_never_read(tmp_path):
    ranked(tmp_path, catalog('edit', 'read'), Model())
    saved, = rows_files(tmp_path)
    good = saved.read_bytes()
    elsewhere = tmp_path / 'elsewhere.bin'
    elsewhere.write_bytes(good)
    for place in ('link', 'pipe'):
        for index in tmp_path.glob(tool_retrieval.INDEX_PREFIX + '*'):
            index.unlink()
        saved.unlink()
        saved.symlink_to(elsewhere) if place == 'link' else os.mkfifo(saved)
        model = Model()
        assert ranked(tmp_path, catalog('edit', 'read'), model) and model.lines == ['edit', 'read'], place
        assert not saved.is_symlink() and saved.read_bytes() == good and elsewhere.read_bytes() == good


def test_the_least_recently_used_lines_go_first_at_the_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(tool_retrieval, 'ROWS_KEPT', 3)
    ranked(tmp_path, catalog('a', 'b', 'c'), Model())
    ranked(tmp_path, catalog('a', 'd'), Model())                       # `a` is used again; `d` is new
    assert kept(tmp_path) == [key('c'), key('a'), key('d')]             # `b`, the least recently used, went


def test_nothing_is_remembered_without_a_pinned_model_a_known_width_or_a_folder(tmp_path):
    folder = tmp_path / 'index'
    for change in ({'persistent_index': False}, {'index_width': None}, {'persistent_index': 'yes'}):
        loose = Model()
        for name, value in change.items():
            setattr(loose, name, value)
        assert ToolRetriever(index_dir=folder).rank(catalog('edit', 'read'), 'change text', loose), change
        assert not folder.exists(), change
    assert ToolRetriever().rank(catalog('edit', 'read'), 'change text', Model())


@pytest.mark.parametrize('fault', ['another width than it said', 'rows not of unit length'])
def test_a_model_whose_rows_cannot_be_kept_still_ranks_and_nothing_is_remembered(tmp_path, fault):
    class Odd(Model):
        index_width = WIDTH + 1 if fault == 'another width than it said' else WIDTH

        def embed_documents(self, texts, *, titles):
            vectors = super().embed_documents(texts, titles=titles)
            return vectors if fault == 'another width than it said' else vectors * 3.0

        def embed_query(self, text):
            return super().embed_query(text)

    folder = tmp_path / 'index'
    found = ToolRetriever(index_dir=folder).rank(catalog('edit', 'read'), 'change text', Odd())
    assert found and found[0]['function']['name'] == 'edit'
    assert not list(folder.glob(ROWS_PREFIX + '*')) if folder.exists() else True


def test_each_model_has_its_own_rows_and_old_ones_are_pruned(tmp_path, monkeypatch):
    monkeypatch.setattr(tool_retrieval, 'ROWS_FILES_KEPT', 2)
    others = [tmp_path / 'notes.idx', tmp_path / (ROWS_PREFIX + 'notes' + INDEX_SUFFIX)]
    for other in others:
        other.write_bytes(b"someone else's file")
        os.utime(other, ns=(0, 0))
    for number in range(4):
        model = Model()
        model.fingerprint = f'model-{number}'
        ranked(tmp_path, catalog('edit', 'read'), model)
        assert model.lines == ['edit', 'read']                          # another model's rows are never used
        newest, = [path for path in rows_files(tmp_path) if path.stat().st_mtime_ns > 0][-1:] or [None]
        os.utime(newest, ns=(number + 1, number + 1)) if newest else None
    assert len([path for path in rows_files(tmp_path) if path not in others]) <= 2
    assert all(other.read_bytes() == b"someone else's file" for other in others)
