"""Actual vendor wire builders preserve the default deferred tool surface."""
import json
from types import SimpleNamespace

import httpx
import pytest

from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.backends.transports import base
from dream.core.providers import get_provider
from test_description_discovery import _started_with
from test_transport_anthropic import transport as claude_transport, payload as claude_payload
from test_transport_responses import transport as grok_transport, payload as grok_payload
from test_transport_antigravity import AntigravityTransport, Credentials, payload as gemini_payload, event, sse
from test_transport_codex import CodexResponsesTransport, _credentials, SOL, FIXTURES


@pytest.mark.parametrize('provider', ['anthropic', 'codex', 'xai', 'gemini'])
async def test_default_deferred_surface_reaches_actual_provider_wire(monkeypatch, provider):
    _started_with(monkeypatch, None)
    async def handler(arguments):
        pytest.fail('No tool should execute in a wire-serialization test')
    tool = SimpleNamespace(name='external_fixture', description='Read synthetic evidence.', handler=handler,
            input_schema={'type': 'object', 'properties': {'evidence': {'type': 'string', 'description': 'DEFERRED_SCHEMA_SENTINEL'}}})
    backend = OpenAICompatBackend(provider=get_provider(provider), model='fixture',
                                  system_prompt='Synthetic instructions', tools=[tool], permission_cb=None)
    backend.n_ctx = 1_000_000
    schemas = backend._request_tools()
    if provider == 'anthropic':
        transport, payload = claude_transport(), claude_payload()
        body = (FIXTURES / 'anthropic_text.sse').read_bytes()
    elif provider == 'codex':
        transport = CodexResponsesTransport(credentials=_credentials(), session_id='wire', model_card=SOL,
                                             timeout=httpx.Timeout(2))
        payload = {'model': 'gpt-6-sol', 'messages': [{'role': 'user', 'content': 'hello'}], 'max_tokens': 256}
        body = (FIXTURES / 'codex_text.sse').read_bytes()
    elif provider == 'xai':
        transport, payload = grok_transport(), grok_payload()
        body = (FIXTURES / 'responses_text.sse').read_bytes()
    else:
        transport, payload = AntigravityTransport(credentials=Credentials(), session_id='wire'), gemini_payload()
        body = sse(event([{'text': 'hello'}])).encode()
    payload['tools'] = schemas
    requests = []
    def send(request):
        requests.append(request)
        return httpx.Response(200, content=body, headers={'content-type': 'text/event-stream'})
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(send))
    try:
        await transport.post(payload)
    finally:
        await transport.aclose()
    assert len(requests) == 1
    wire = json.loads(requests[0].content)
    text = json.dumps(wire)
    assert 'tool_schema' in text and 'tool_call' in text and 'external_fixture' in text
    assert 'DEFERRED_SCHEMA_SENTINEL' not in text      # the definition stays behind the lookup
    assert 'external_fixture(evidence?)' in text         # DREAM-706: its line names its arguments, nothing more
