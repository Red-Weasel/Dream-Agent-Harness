"""Malformed local catalog metadata must not break pickers or UTF-8 responses."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from dream.core.model_catalog import model_choices


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    return tmp_path / 'models_cache.json'


@pytest.mark.parametrize('surrogate', ['\ud800', '\udbff', '\udc00', '\udfff'])
def test_surrogate_model_id_is_skipped_but_valid_neighbor_survives(cache, surrogate):
    cache.write_text(json.dumps({'models': [
        {'slug': 'bad-' + surrogate, 'visibility': 'list'},
        {'slug': 'valid-model', 'visibility': 'list'},
    ]}))
    choices = model_choices('codex')
    assert not any(row['id'].startswith('bad-') for row in choices)
    assert choices[-1]['id'] == 'valid-model'
    json.dumps(choices, ensure_ascii=False).encode('utf-8')


@pytest.mark.parametrize('surrogate', ['\ud800', '\udfff'])
def test_surrogate_label_falls_back_to_model_id(cache, surrogate):
    cache.write_text(json.dumps({'models': [
        {'slug': 'valid-model', 'display_name': 'Bad ' + surrogate, 'visibility': 'list'},
    ]}))
    choices = model_choices('codex')
    assert choices[-1]['label'] == 'valid-model'
    json.dumps(choices, ensure_ascii=False).encode('utf-8')


def test_valid_unicode_and_json_surrogate_pairs_remain_supported(cache):
    # json.dumps escapes this supplementary code point as a valid surrogate pair.
    slug, label = 'modèle-\U0001f680', '模型 \U0001f680'
    cache.write_text(json.dumps({'models': [
        {'slug': slug, 'display_name': label, 'visibility': 'list'},
    ]}))
    choice = model_choices('codex')[-1]
    assert (choice['id'], choice['label']) == (slug, label)


@pytest.mark.parametrize('opening,closing', [('[', ']'), ('{"nested":', '}')])
def test_excessively_nested_cache_falls_back_and_can_recover(cache, opening, closing):
    baseline = model_choices('codex')
    # CPython 3.12's C JSON decoder has its own recursion budget, independent
    # of sys.getrecursionlimit(); this exceeds both current decoder budgets.
    depth = 20_000
    raw = ('{"models":[],"extra":' + opening * depth + '0' + closing * depth + '}').encode()
    assert len(raw) < 2_000_000  # Exercise the decoder limit, not the byte limit.
    cache.write_bytes(raw)
    assert model_choices('codex') == baseline
    assert cache.read_bytes() == raw
    cache.write_text('{"models":[{"slug":"recovered","visibility":"list"}]}')
    assert model_choices('codex')[-1]['id'] == 'recovered'


@pytest.mark.parametrize('timestamp', [
    '2026-01-01T12:00:00.1234567junk+00:00',
    '2026-01-01T12:00:+00:00',
    '2026-01-01T12.5+00:00',
    '2026-01-01T12:00:00:5+00:00',
    '2026-01-01Z12:00:00+00:00',
    '2026-01-01T12:00:00+00:99',
    '2026-01-01T12:00:00+24:00',
])
def test_malformed_freshness_is_unknown(cache, timestamp):
    cache.write_text(json.dumps({'fetched_at': timestamp, 'models': [
        {'slug': 'valid-model', 'visibility': 'list'},
    ]}))
    choice = model_choices('codex')[-1]
    assert choice['catalog_freshness'] == 'unknown'
    assert 'catalog_fetched_at' not in choice


@pytest.mark.parametrize('utc_suffix', ['Z', 'z', '+00:00'])
def test_valid_timezone_timestamp_is_recent(cache, utc_suffix):
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat().removesuffix('+00:00') + utc_suffix
    cache.write_text(json.dumps({'fetched_at': stamp, 'models': [
        {'slug': 'valid-model', 'visibility': 'list'},
    ]}))
    assert model_choices('codex')[-1]['catalog_freshness'] == 'recent'
