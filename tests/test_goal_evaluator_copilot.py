"""Offline goal grading through Copilot's real transport and all wire encoders."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from dream.core import copilot_catalog
from dream.core.backends import direct
from dream.core.backends.transports import base
from dream.core.providers import get_provider
from dream.core.session_goal import evaluate_goal, goal_evaluator_settings
from dream.core.signin.credentials import SignedOut
from test_copilot_catalog import Credentials, model
from test_transport_copilot import Stream

ENDPOINTS = ['/chat/completions', '/responses', '/v1/messages']
VERDICT = json.dumps({'verdict': 'met', 'reason': 'The supplied check passed.'})


def completion(endpoint, text=VERDICT):
    if endpoint == '/chat/completions':
        return 'data: ' + json.dumps({'model': 'fixture', 'choices': [
            {'index': 0, 'delta': {'content': text}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 7, 'completion_tokens': 3}}) + '\n\ndata: [DONE]\n\n'
    fixture = 'responses_text.sse' if endpoint == '/responses' else 'anthropic_text.sse'
    events = []
    for line in (Path(__file__).parent / 'transport_fixtures' / fixture).read_text().splitlines():
        if line.startswith('data: '):
            event = json.loads(line[6:])
            if event['type'] == 'response.output_text.delta':
                event['delta'] = text if event['sequence_number'] == 2 else ''
            if event['type'] == 'content_block_delta':
                event['delta']['text'] = text
            line = 'data: ' + json.dumps(event)
        events.append(line)
    return '\n'.join(events) + '\n\n'


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv('DREAM_EVALUATOR_PROVIDER', 'copilot')
    monkeypatch.setenv('DREAM_EVALUATOR_MODEL', 'fixture')
    monkeypatch.delenv('DREAM_EVALUATOR_TIMEOUT', raising=False)
    credentials = Credentials()
    monkeypatch.setattr(copilot_catalog, 'catalog', copilot_catalog.Catalog())
    def credentials_for(provider):
        assert provider == 'copilot'  # No other account or fallback can be used.
        return credentials
    monkeypatch.setattr(direct, 'credentials_for', credentials_for)
    transports = []
    original = direct.make_transport
    def make_transport(provider, model, **kwargs):
        assert provider.key == 'copilot' and model == 'fixture'
        transport = original(provider, model, **kwargs)
        transports.append(transport)
        return transport
    monkeypatch.setattr(direct, 'make_transport', make_transport)
    usage = []
    meter = SimpleNamespace(check=lambda: None,
                            usage=lambda value, *, phase: usage.append((value, phase)))
    engine = SimpleNamespace(provider=get_provider('machx'), model='worker', shared_signin=False,
                             session_id='fixture-goal-owner', runtime_meter=meter, profile=None)
    return SimpleNamespace(engine=engine, credentials=credentials, transports=transports, usage=usage)


def wire(monkeypatch, endpoint, response):
    requests = []
    def handle(request):
        requests.append(request)
        if request.url.path == '/models':
            return httpx.Response(200, json={'data': [model(endpoints=[endpoint])]})
        assert request.url.path == endpoint
        body = json.loads(request.content)
        assert not body.get('tools')
        assert body['tool_choice'] == ({'type': 'none'} if endpoint == '/v1/messages' else 'none')
        assert body['model'] == 'fixture'
        return response()
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(handle))
    return requests


def assert_closed(configured):
    assert len(configured.transports) == 1
    transport = configured.transports[0]
    assert not transport.opened and transport._client.is_closed


@pytest.mark.parametrize('endpoint', ENDPOINTS)
async def test_goal_transport_sends_no_tools_and_attributes_usage(monkeypatch, configured, endpoint):
    requests = wire(monkeypatch, endpoint, lambda: httpx.Response(200, text=completion(endpoint)))
    result = await evaluate_goal(configured.engine, 'Checks pass', [{'role': 'tool', 'content': 'PASS'}])
    assert result['verdict'] == 'met' and result['provider'] == 'copilot'
    assert result['tokens'] > 0
    assert configured.usage[0][1] == 'goal-evaluator:copilot:lead'
    assert [r.url.path for r in requests] == ['/models', endpoint]
    assert_closed(configured)


@pytest.mark.parametrize('endpoint', ENDPOINTS)
@pytest.mark.parametrize('failure', ['invalid_verdict', 'truncated', 'http', 'auth'])
async def test_goal_failures_close_without_fallback_or_replay(monkeypatch, configured, endpoint, failure):
    def response():
        if failure in ('http', 'auth'):
            return httpx.Response(500 if failure == 'http' else 401, json={'error': {'message': 'fixture failure'}})
        return httpx.Response(200, text=('data: {}\n\n' if failure == 'truncated'
                                        else completion(endpoint, 'not a verdict')))
    requests = wire(monkeypatch, endpoint, response)
    with pytest.raises(ValueError):
        await evaluate_goal(configured.engine, 'Checks pass', 'PASS')
    assert [r.url.path for r in requests] == ['/models', endpoint]
    assert_closed(configured)


@pytest.mark.parametrize('finish,delta', [
    ('content_filter', {'content': VERDICT}),
    ('tool_calls', {'tool_calls': [{'index': 0, 'id': 'call', 'type': 'function',
                                  'function': {'name': 'run_bash', 'arguments': '{}'}}]}),
    ('stop', {'tool_calls': [{'index': 0, 'id': 'call', 'type': 'function',
                            'function': {'name': 'run_bash', 'arguments': '{}'}}]}),
])
async def test_refusal_and_tool_output_cannot_become_a_verdict(monkeypatch, configured, finish, delta):
    body = 'data: ' + json.dumps({'choices': [{'delta': delta, 'finish_reason': finish}]}) + '\n\ndata: [DONE]\n\n'
    requests = wire(monkeypatch, '/chat/completions', lambda: httpx.Response(200, text=body))
    with pytest.raises(ValueError, match='without tool calls'):
        await evaluate_goal(configured.engine, 'Checks pass', 'PASS')
    assert len(requests) == 2
    assert_closed(configured)


@pytest.mark.parametrize('endpoint', ENDPOINTS)
async def test_explicit_refusal_cannot_accept_verdict_shaped_text(monkeypatch, configured, endpoint):
    body = completion(endpoint)
    if endpoint == '/chat/completions':
        event = json.loads(body.splitlines()[0][6:])
        event['choices'][0]['delta']['refusal'] = 'Request refused'
        body = 'data: ' + json.dumps(event) + '\n\ndata: [DONE]\n\n'
    elif endpoint == '/responses':
        body = body.replace('response.output_text.delta', 'response.refusal.delta')
    else:
        body = body.replace('end_turn', 'refusal')
    requests = wire(monkeypatch, endpoint, lambda: httpx.Response(200, text=body))
    with pytest.raises(ValueError, match='without tool calls'):
        await evaluate_goal(configured.engine, 'Checks pass', 'PASS')
    assert len(requests) == 2
    assert_closed(configured)


async def test_legacy_function_call_with_verdict_cannot_complete_goal(monkeypatch, configured):
    event = {'choices': [{'delta': {'content': VERDICT,
             'function_call': {'name': 'run_bash', 'arguments': '{}'}}, 'finish_reason': 'stop'}]}
    body = 'data: ' + json.dumps(event) + '\n\ndata: [DONE]\n\n'
    requests = wire(monkeypatch, '/chat/completions', lambda: httpx.Response(200, text=body))
    with pytest.raises(ValueError, match='invalid response'):
        await evaluate_goal(configured.engine, 'Checks pass', 'PASS')
    assert len(requests) == 2
    assert_closed(configured)


@pytest.mark.parametrize('endpoint', ENDPOINTS)
async def test_cancel_closes_provider_stream_and_client(monkeypatch, configured, endpoint):
    entered = asyncio.Event()
    stream = Stream(entered)
    requests = wire(monkeypatch, endpoint, lambda: httpx.Response(200, stream=stream))
    task = asyncio.create_task(evaluate_goal(configured.engine, 'Checks pass', 'PASS'))
    try:
        await asyncio.wait_for(entered.wait(), 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert stream.closed and len(requests) == 2
    assert_closed(configured)


async def test_signed_out_has_no_request_or_fallback(monkeypatch, configured):
    configured.credentials.value = None
    requests = wire(monkeypatch, '/chat/completions', lambda: pytest.fail('No inference expected'))
    with pytest.raises(SignedOut, match='Sign in'):
        await evaluate_goal(configured.engine, 'Checks pass', 'PASS')
    assert requests == []
    assert_closed(configured)


def test_missing_model_and_empty_catalog_explain_selection(monkeypatch, configured):
    monkeypatch.delenv('DREAM_EVALUATOR_MODEL')
    with pytest.raises(ValueError, match='Choose a model'):
        goal_evaluator_settings(configured.engine)
    assert not configured.transports


async def test_explicit_model_not_in_catalog_does_not_run_another_model(monkeypatch, configured):
    requests = []
    def answer(request):
        requests.append(request)
        assert request.url.path == '/models'
        return httpx.Response(200, json={'data': [model('different-model')]})
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(answer))
    with pytest.raises(copilot_catalog.CatalogUnavailable):
        await evaluate_goal(configured.engine, 'Checks pass', 'PASS')
    assert len(requests) == 1
    assert_closed(configured)
