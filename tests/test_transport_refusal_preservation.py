"""Refusals survive shared wire translation and non-streaming assembly."""
import json

import pytest

from dream.core.backends.transports.base import assemble_body
from dream.core.backends.transports.responses import responses_stream_to_chunks


async def values(items):
    for item in items:
        yield item


async def test_assembly_preserves_split_refusal_alongside_text_and_usage():
    chunks = [
        {'choices': [{'delta': {'refusal': 'Cannot ', 'content': 'Visible '}}]},
        {'choices': [{'delta': {'refusal': 'comply.', 'content': 'answer.'}, 'finish_reason': 'stop'}],
         'usage': {'prompt_tokens': 3, 'completion_tokens': 2}},
    ]
    result = await assemble_body(values(['data: ' + json.dumps(chunk) for chunk in chunks] + ['data: [DONE]']))
    assert result['choices'][0]['message'] == {
        'role': 'assistant', 'content': 'Visible answer.', 'refusal': 'Cannot comply.'}
    assert result['usage'] == {'prompt_tokens': 3, 'completion_tokens': 2}


@pytest.mark.parametrize('refusal', [False, 7, {}, [], ['refusal']])
async def test_malformed_refusal_is_protocol_failure(refusal):
    chunk = {'choices': [{'delta': {'content': 'answer', 'refusal': refusal}, 'finish_reason': 'stop'}]}
    result = await assemble_body(values(['data: ' + json.dumps(chunk), 'data: [DONE]']))
    assert result['error']['code'] == 'protocol_error'


@pytest.mark.parametrize('function_call', [
    {'name': 'run_bash', 'arguments': '{}'}, {'arguments': '{}'}, {}, 'malformed',
])
async def test_legacy_function_call_is_not_silently_discarded(function_call):
    chunk = {'choices': [{'delta': {'content': 'answer', 'function_call': function_call},
                          'finish_reason': 'stop'}]}
    result = await assemble_body(values(['data: ' + json.dumps(chunk), 'data: [DONE]']))
    assert result['error']['code'] == 'protocol_error'


@pytest.mark.parametrize('where', ['delta', 'item_done', 'terminal'])
async def test_responses_refusal_marks_terminal_failure_without_hiding_text(where):
    refusal_item = {'type': 'message', 'id': 'message', 'role': 'assistant',
                    'content': [{'type': 'refusal', 'refusal': 'Cannot comply.'}]}
    events = [
        {'type': 'response.created', 'response': {'id': 'response'}},
        {'type': 'response.output_item.added', 'output_index': 0,
         'item': {'type': 'message', 'id': 'message'}},
        {'type': 'response.refusal.delta' if where == 'delta' else 'response.output_text.delta',
         'output_index': 0, 'delta': 'Cannot comply.'},
    ]
    if where == 'item_done':
        events.append({'type': 'response.output_item.done', 'output_index': 0, 'item': refusal_item})
    events.append({'type': 'response.completed', 'response': {
        'status': 'completed', 'output': [refusal_item] if where == 'terminal' else [],
        'usage': {'input_tokens': 3, 'output_tokens': 2}}})
    chunks = responses_stream_to_chunks(values(events), model='fixture')
    result = await assemble_body(chunks)
    assert result['choices'][0]['finish_reason'] == 'content_filter'
    assert result['choices'][0]['message']['content'] == 'Cannot comply.'


async def test_non_refusal_message_remains_successful():
    events = [
        {'type': 'response.output_item.added', 'output_index': 0,
         'item': {'type': 'message', 'id': 'message'}},
        {'type': 'response.output_text.delta', 'output_index': 0, 'delta': 'Answer'},
        {'type': 'response.completed', 'response': {'status': 'completed', 'output': [
            {'type': 'message', 'content': [{'type': 'output_text', 'text': 'Answer'}]}]}},
    ]
    result = await assemble_body(responses_stream_to_chunks(values(events), model='fixture'))
    assert result['choices'][0]['finish_reason'] == 'stop'
    assert result['choices'][0]['message']['content'] == 'Answer'
