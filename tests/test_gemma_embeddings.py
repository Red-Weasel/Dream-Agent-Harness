"""CPU Gemma embedding contract without a model download."""
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from dream.memory.embeddings import Embedder


@pytest.fixture
def runtime(monkeypatch):
    calls = []
    class Model:
        def __init__(self, name, **kwargs):
            calls.append(('load', name, kwargs))
        def encode(self, texts, **kwargs):
            calls.append(('encode', texts, kwargs))
            return np.tile(np.arange(1, 769, dtype='float32'), (len(texts), 1))
    monkeypatch.setitem(sys.modules, 'sentence_transformers', SimpleNamespace(SentenceTransformer=Model))
    return calls


def test_gemma2_uses_cpu_text_only_pinned_local_weights_and_distinct_prompts(runtime):
    e = Embedder('google/embeddinggemma-2')
    assert not runtime
    q = e.embed_query('modify source')
    d = e.embed_document('Replace a unique string.', title='str_replace_edit')
    load = runtime[0]
    assert load[2]['device'] == 'cpu'
    assert load[2]['local_files_only'] is True
    assert load[2]['trust_remote_code'] is False
    assert len(load[2]['revision']) == 40
    assert load[2]['config_kwargs'] == {'vision_config': None, 'audio_config': None}
    assert load[2]['model_kwargs']['torch_dtype'] == 'float32'
    texts = [text for call in runtime if call[0] == 'encode' for text in call[1]]
    assert 'task: search result | query: modify source' in texts
    assert 'title: str_replace_edit | text: Replace a unique string.' in texts
    assert q.shape == d.shape == (768,)
    assert q.dtype == np.float32
    assert float(np.linalg.norm(q)) == pytest.approx(1)
    assert e.status()['available'] is True


def test_original_gemma_does_not_get_multimodal_loader_options(runtime):
    e = Embedder('google/embeddinggemma-300m')
    assert e.embed_document('a document') is not None
    assert 'config_kwargs' not in runtime[0][2]


def test_fingerprint_covers_revision_and_model_without_loading(runtime):
    a = Embedder('google/embeddinggemma-2')
    b = Embedder('google/embeddinggemma-2', revision='b' * 40)
    c = Embedder('google/embeddinggemma-300m')
    assert len({a.fingerprint, b.fingerprint, c.fingerprint}) == 3
    assert a.fingerprint == Embedder('google/embeddinggemma-2').fingerprint
    assert not runtime


def test_failed_load_is_visible_and_falls_back_without_repeated_loading(monkeypatch):
    calls = []
    def fail(*args, **kwargs):
        calls.append(1)
        raise OSError('fixture missing checkpoint')
    monkeypatch.setitem(sys.modules, 'sentence_transformers', SimpleNamespace(SentenceTransformer=fail))
    e = Embedder('google/embeddinggemma-2')
    assert e.embed_query('x') is None
    assert not e.available()
    assert e.status()['error']
    assert len(calls) == 1


@pytest.mark.parametrize('value', [np.zeros(768), np.full(768, np.nan), np.full(768, np.inf), np.ones(5)])
def test_invalid_gemma_vectors_are_never_used(runtime, monkeypatch, value):
    model = sys.modules['sentence_transformers'].SentenceTransformer
    monkeypatch.setattr(model, 'encode', lambda self, texts, **kwargs: np.array([value] * len(texts)))
    assert Embedder('google/embeddinggemma-2').embed_query('x') is None


def test_status_inspection_never_loads_and_shared_sessions_reuse_weights(runtime):
    from dream.memory.embeddings import shared_embedder
    shared_embedder.cache_clear()
    a = shared_embedder()
    assert a is shared_embedder()
    assert a.status()['loaded'] is False
    assert not runtime
    shared_embedder.cache_clear()


def test_production_defaults_select_gemma_and_explicit_optout_works(tmp_path):
    import json
    import os
    import subprocess
    env = dict(os.environ, DREAM_ROOT=str(tmp_path))
    for key in ('DREAM_SEMANTIC_MEMORY', 'DREAM_EMBED_MODEL'):
        env.pop(key, None)
    code = 'import json;from dream import config;print(json.dumps([config.SEMANTIC_MEMORY,config.EMBED_MODEL]))'
    assert json.loads(subprocess.check_output([sys.executable, '-c', code], env=env)) == [True, 'google/embeddinggemma-2']
    env['DREAM_SEMANTIC_MEMORY'] = '0'
    assert json.loads(subprocess.check_output([sys.executable, '-c', code], env=env))[0] is False


async def test_actual_engine_start_installs_selected_shared_embedder(monkeypatch):
    from dream import config, presets
    from dream.core.engine import Engine
    from dream.memory import embeddings
    monkeypatch.setattr(config, 'SEMANTIC_MEMORY', True)
    monkeypatch.setattr(config, 'RERANK', False)
    monkeypatch.setattr(presets, 'start_session', lambda: ('fixture', None))
    selected = object()
    calls = []
    def factory(name, **kwargs):
        calls.append((name, kwargs))
        return selected
    monkeypatch.setattr(embeddings, 'shared_embedder', factory)
    class MemoryOpened(Exception):
        pass
    def open_memory(embedder, reranker):
        assert embedder is selected and reranker is None
        raise MemoryOpened
    engine = Engine.__new__(Engine)
    engine._open_memory = open_memory
    with pytest.raises(MemoryOpened):
        await engine._start()
    assert calls == [(config.EMBED_MODEL, {'revision': config.EMBED_REVISION, 'cache_dir': config.EMBED_CACHE})]
