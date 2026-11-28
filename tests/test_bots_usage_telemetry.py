import json
import pytest
from dream.telemetry.turn import TurnTiming


def test_aggregate_includes_evicted_requests_and_snapshot_is_independent():
    t = TurnTiming()
    for n in range(100):
        t.request(1, usage={'prompt_tokens': 3, 'completion_tokens': 2} if n < 90 else None)
    data = t.summary()
    assert len(data['requests']) == 64
    assert data['tokens']['requests'] == 100
    assert data['tokens']['input_tokens'] == 270
    assert data['tokens']['output_tokens'] == 180
    assert data['tokens']['input_missing_requests'] == 10
    data['tokens']['input_tokens'] = 999
    assert t.summary()['tokens']['input_tokens'] == 270


def test_canonical_prompt_includes_cache_raw_anthropic_counts_add_once():
    t = TurnTiming()
    t.request(1, usage={'prompt_tokens': 30, 'input_tokens': 10,
        'cache_read_input_tokens': 15, 'cache_creation_input_tokens': 5})
    t.request(1, usage={'input_tokens': 10, 'cache_read_input_tokens': 15, 'cache_creation_input_tokens': 5})
    t.request(1, usage={'input_tokens': 10, 'input_tokens_details': {'cached_tokens': 4}})
    data = t.summary()['tokens']
    assert data['input_tokens'] == 70
    assert data['cache_read_tokens'] == 34
    assert data['cache_creation_tokens'] == 10
    assert data['input_partial_requests'] == 0


@pytest.mark.parametrize('value', [True, -1, float('nan'), float('inf'), 2.5, '2', None])
def test_invalid_and_missing_are_not_zero(value):
    t = TurnTiming()
    t.request(1, usage={'prompt_tokens': value, 'completion_tokens': value})
    data = t.summary()['tokens']
    assert data['input_tokens'] is None and data['output_tokens'] is None
    assert data['input_missing_requests'] == data['output_missing_requests'] == 1
    json.dumps(data, allow_nan=False)


def test_explicit_zero_and_partial_anthropic_report_are_distinct():
    t = TurnTiming()
    t.configure({'provider': 'anthropic'})
    t.request(1, usage={'input_tokens': 0, 'output_tokens': 0})
    t.request(1, usage={'cache_read_input_tokens': 7})
    data = t.summary()['tokens']
    assert data['input_tokens'] == 7 and data['output_tokens'] == 0
    assert data['input_partial_requests'] == 2
    assert data['input_reported_requests'] == 2
    assert data['cache_creation_tokens'] is None
