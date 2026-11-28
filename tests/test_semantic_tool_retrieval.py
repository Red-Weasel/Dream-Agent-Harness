"""Hybrid discovery preserves authorization and keyword fallback."""
from types import SimpleNamespace

import numpy as np

from dream.core.tool_retrieval import ToolRetriever
from dream.tools.context import bind_context
from test_description_discovery_http import _backend
from test_description_discovery_http import _tool
from dream.tools.files import str_replace_edit
from dream.tools.native import read_file


class Embedder:
    fingerprint = 'fixture-gemma'
    def __init__(self):
        self.batches = []
    def embed_documents(self, texts, *, titles):
        self.batches.append(titles)
        return np.array([[1., 0.] if 'str_replace_edit' == t else [0., 1.] for t in titles])
    def embed_query(self, text):
        return np.array([1., 0.])


def test_hybrid_paraphrase_is_ranked_without_exposing_or_executing_other_tools():
    e = Embedder()
    backend = _backend([str_replace_edit, read_file], mode='descriptions')
    backend.provider.key = 'machx'
    with bind_context(SimpleNamespace(store=SimpleNamespace(embedder=e))):
        text, failed = backend._discovery_lookup('', 'modify source')
        assert not failed and 'str_replace_edit' in text
        restricted, failed = backend._discovery_lookup('', 'modify source', within={'read_file'})
    assert not failed and 'str_replace_edit' not in restricted
    assert 'read_file' in restricted
    assert len(e.batches) == 2


def test_semantic_catalog_cache_invalidates_for_edits_removal_and_model_change():
    search = ToolRetriever()
    e = Embedder()
    def catalog(description):
        # a tool without a written one-liner: its line, the text the search reads (DREAM-664), is its description
        return [{'function': {'name': 'zz_reader', 'description': description}}]
    assert search.rank(catalog('read'), 'modify source', e)
    assert search.rank(catalog('read'), 'modify source', e)
    assert len(e.batches) == 1
    assert search.rank(catalog('different'), 'modify source', e)
    e.fingerprint = 'different-model'
    assert search.rank(catalog('different'), 'modify source', e)
    assert len(e.batches) == 3
    assert search.rank([], 'modify source', e) is None


def test_a_missing_model_keeps_word_matching_and_a_remote_provider_is_ranked_too():
    backend = _backend([str_replace_edit], mode='descriptions')
    backend.provider.key = 'machx'
    e = Embedder()
    e.embed_documents = lambda *a, **kw: None
    with bind_context(SimpleNamespace(store=SimpleNamespace(embedder=e))):
        assert 'No enabled tool matches' in backend._discovery_lookup('', 'modify source')[0]
        assert 'str_replace_edit' in backend._discovery_lookup('', 'replace strings')[0]
    # DREAM-653: a cloud account's session is ranked by the embedding model as a local one is (the owner's design)
    for key in ('openai', 'codex', 'anthropic', 'antigravity'):
        backend.provider.key = key
        with bind_context(SimpleNamespace(store=SimpleNamespace(embedder=Embedder()))):
            assert 'str_replace_edit' in backend._discovery_lookup('', 'modify source')[0]
    with bind_context(SimpleNamespace(store=SimpleNamespace(embedder=None))):      # no model in this session
        assert 'No enabled tool matches' in backend._discovery_lookup('', 'modify source')[0]


def test_gemma_result_survives_more_than_eight_keyword_hits_in_both_modes():
    tools = [_tool(f'generic_{i}', [], description='Read a file.') for i in range(8)]
    tools.append(str_replace_edit)
    for mode in ('descriptions', 'default'):
        backend = _backend(tools, mode=mode)
        backend._deferred_now = {t.name for t in tools}
        with bind_context(SimpleNamespace(store=SimpleNamespace(embedder=Embedder()))):
            text, failed = backend._lookup_tool_schema('', 'file')
        assert not failed and 'str_replace_edit' in text
        assert len([line for line in text.splitlines() if ' — ' in line]) <= 8
