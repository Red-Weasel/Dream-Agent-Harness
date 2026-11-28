"""Irreducible protocol history refuses admission without losing owner input."""
from copy import deepcopy

import pytest

from dream.core.context_budget import ContextOverflow
from test_compaction import _backend


def protocol_floor():
    backend = _backend(n_ctx=16_384)
    backend._local_options = {'max_tokens': 8_000}
    backend.messages = [
        {'role': 'system', 'content': 'Standing instructions must survive.'},
        {'role': 'user', 'content': 'Original owner task.\n\n[id:m0001]'},
    ]
    for index in range(400):
        call_id = f'call-{index}'
        backend.messages.extend([
            {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': call_id, 'type': 'function', 'function': {
                    'name': 'read_file', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': call_id,
             'content': '[elided: read_file result, 12000 chars]'},
            {'role': 'user', 'name': 'dream_visual_evidence',
             'content': '[elided: visual evidence; reopen the source image if needed]'},
        ])
    backend._msg_seq = 1
    return backend


def assert_protocol_pairs(messages):
    calls = [call['id'] for message in messages for call in message.get('tool_calls', [])]
    results = [message['tool_call_id'] for message in messages if message['role'] == 'tool']
    assert calls == results == [f'call-{index}' for index in range(400)]


def test_irreducible_admission_preserves_every_message_and_tool_pair():
    backend = protocol_floor()
    backend.messages.append({'role': 'user', 'content': 'Current owner request.\n\n[id:m0002]'})
    before = deepcopy(backend.messages)

    for _ in range(2):
        with pytest.raises(ContextOverflow, match='current request were preserved; no request was sent'):
            backend._admit_request(backend.messages, [])
        assert backend.messages == before
        assert backend.context_report['input_tokens'] > backend.context_report['window']
        assert backend.context_report['elided_messages'] == 0
        assert_protocol_pairs(backend.messages)


@pytest.mark.parametrize('configured', [True, False], ids=['configured', 'assumed'])
def test_oversized_compaction_notice_explains_admission_before_sending(configured):
    backend = protocol_floor()
    if not configured:
        backend.n_ctx = None
        backend._local_options = {}
        assert backend.capability_status()['context_tokens']['known'] is False
    # Prime synthetic usage: the startup character estimate omits this floor's
    # accumulated template cost, while a counted history crosses the trigger.
    backend._mark_sent(backend.messages, [])
    backend._record_calibration(42_821)
    before = deepcopy(backend.messages)

    events = backend._maybe_compact()
    notice = ' '.join(str(event.data) for event in events if event.kind == 'system').lower()

    assert 'admission' in notice and 'before sending' in notice
    assert 'estimated' in notice and 'configured or known limits' in notice
    assert 'may refuse' in notice
    assert 'handoff' in notice and 'larger' in notice
    assert 'server may refuse or truncate' not in notice
    assert backend.messages == before
    assert_protocol_pairs(backend.messages)


async def test_turn_reports_context_overflow_before_touching_transport():
    backend = protocol_floor()
    before = deepcopy(backend.messages)
    requests = []

    class ForbiddenClient:
        def stream(self, *args, **kwargs):
            requests.append((args, kwargs))
            pytest.fail('Irreducible history reached provider transport')

    backend._client = ForbiddenClient()
    events = [event async for event in backend.ask('Keep this current owner request.')]

    result, = [event.data for event in events if event.kind == 'result']
    assert result['is_error'] is True and result['subtype'] == 'context_overflow'
    assert any(event.kind == 'error' and 'no request was sent' in event.data for event in events)
    assert backend.messages[:len(before)] == before
    assert backend.messages[-1]['role'] == 'user'
    assert 'Keep this current owner request.' in backend.messages[-1]['content']
    assert_protocol_pairs(backend.messages)
    assert requests == []
