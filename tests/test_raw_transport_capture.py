"""Private traces come from actual provider bodies before wire translation."""
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from dream.core.backends.transports import base
from dream.core.backends.transports.chat import ChatCompletionsTransport
from dream.core.backends.transports.antigravity import AntigravityTransport
from dream.tools.context import bind_context
from test_transport_anthropic import transport as claude_transport, payload as claude_payload
from test_transport_responses import transport as grok_transport, payload as grok_payload
from test_transport_antigravity import Credentials, payload as gemini_payload, sse, event
from test_transport_codex import CodexResponsesTransport, _credentials, SOL

FIXTURES = Path(__file__).parent / 'transport_fixtures'


@pytest.mark.parametrize('provider', ['claude', 'codex', 'grok', 'gemini', 'local'])
async def test_provider_wire_bodies_are_retained_without_authorization(provider, monkeypatch, tmp_path):
    monkeypatch.setenv('DREAM_RAW_TRACE', '1')
    if provider == 'claude':
        transport, payload = claude_transport('managed'), claude_payload(reasoning_effort='max')
        body = (FIXTURES / 'anthropic_thinking.sse').read_bytes()
    elif provider == 'grok':
        transport, payload = grok_transport(), grok_payload()
        body = (FIXTURES / 'responses_text.sse').read_bytes()
    elif provider == 'codex':
        transport = CodexResponsesTransport(credentials=_credentials(), session_id='wire-session',
                                             model_card=SOL, timeout=httpx.Timeout(2))
        payload = {'model': 'gpt-6-sol', 'messages': [{'role': 'user', 'content': 'hello'}], 'max_tokens': 256}
        body = (FIXTURES / 'codex_reasoning.sse').read_bytes()
    elif provider == 'gemini':
        transport, payload = AntigravityTransport(credentials=Credentials(), session_id='wire-session'), gemini_payload()
        body = sse(event([{'text': 'wire-thought', 'thought': True}, {'text': 'hello'}])).encode()
    else:
        transport = ChatCompletionsTransport(base_url='https://local.invalid/v1', api_key='SYNTHETIC_SECRET_TOKEN',
                                             timeout=httpx.Timeout(2))
        payload = {'model': 'local-fixture', 'messages': [{'role': 'user', 'content': 'hello'}], 'max_tokens': 256}
        body = (FIXTURES / 'chat_text.sse').read_bytes()
    requests = []
    def send(request):
        requests.append(request)
        return httpx.Response(200, content=body, headers={'content-type': 'text/event-stream',
                             'set-cookie': 'SYNTHETIC_SECRET_COOKIE'})
    # Chat constructs its client immediately. Rebuild it after injecting mock I/O.
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(send))
    if provider == 'local':
        await transport.aclose()
    context = SimpleNamespace(workspace=tmp_path, session_id='wire-session')
    try:
        with bind_context(context):
            await transport.open()
            await transport.post(payload)
    finally:
        await transport.aclose()
    assert len(requests) == 1
    raw = tmp_path / '.dream/raw/wire-session'
    responses = list(raw.glob('*.response.bin'))
    assert len(responses) == 1
    assert responses[0].read_bytes() == body
    request = json.loads(next(raw.glob('*.request.json')).read_bytes())
    assert request == json.loads(requests[0].content)
    persisted = b'\n'.join(p.read_bytes() for p in raw.iterdir() if p.is_file())
    assert b'SYNTHETIC_SECRET_COOKIE' not in persisted
    assert b'SYNTHETIC_SECRET_TOKEN' not in persisted
    assert b'fixture-oauth-token-' not in persisted
    assert b'fixture-grok-token-' not in persisted
    assert b'fixture-access' not in persisted
    assert b'authorization' not in persisted.lower()


async def test_structured_tool_results_and_worker_events_are_saved_before_normalization(monkeypatch, tmp_path):
    from dream.core.backends.openai_compat import _AGENT_ACTIVITY
    from test_compaction import _backend, _tool
    monkeypatch.setenv('DREAM_RAW_TRACE', '1')
    context = SimpleNamespace(workspace=tmp_path, session_id='worker-session')
    result = {'content': [{'type': 'text', 'text': 'plain'},
                          {'type': 'image', 'mimeType': 'image/png', 'data': 'synthetic-image'}],
              'structuredContent': {'full': 'z' * 6000}, 'isError': False}
    async def handler(args):
        return result
    backend = _backend([_tool('read_file', handler)])
    identity = {'run_id': 'synthetic-worker', 'agent': 'researcher'}
    token = _AGENT_ACTIVITY.set(identity)
    try:
        with bind_context(context):
            text, failed = await backend._exec_tool('read_file', {})
            # No UI subscriber: raw worker evidence must still be saved in full.
            backend._agent_activity('thinking_delta', text='w' * 12000)
    finally:
        _AGENT_ACTIVITY.reset(token)
    assert not failed
    assert 'structuredContent' not in str(text)
    records = [json.loads(line) for line in next((tmp_path / '.dream/raw').rglob('events.jsonl')).read_text().splitlines()]
    assert records[0]['data']['result'] == result
    assert records[0]['worker']['run_id'] == 'synthetic-worker'
    assert records[1]['data']['text'] == 'w' * 12000
