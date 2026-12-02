"""Instance limits must reach real provider request builders, with no network."""
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from dream.bots.engine import configure_bot_limits
from dream.core.backends import direct
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.backends.transports import base
from dream.core.context_budget import ContextOverflow
from dream.core.profiles import PROFILES
from dream.core.providers import PROVIDERS
from test_direct_backends import anthropic_events, gemini_events, sse


MODELS = {'anthropic': 'claude-opus-5-5', 'grok': 'grok-4.7',
          'gemini': 'gemini-3.1-pro-preview', 'codex': 'gpt-6-sol', 'machx': 'fixture-local'}


class Credentials:
    async def current(self):
        return SimpleNamespace(access='synthetic-token', refresh='synthetic-refresh', account='fixture', project=None)
    async def bearer(self):
        return 'synthetic-token'


def make_backend(kind, monkeypatch, requests, *, limit=512, context=8192):
    def handle(request):
        requests.append(json.loads(request.content))
        if kind == 'machx':
            return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': 'complete'}, 'finish_reason': 'stop'}]})
        if kind == 'anthropic':
            text = sse(anthropic_events())
        elif kind == 'gemini':
            text = sse([{'response': row} for row in gemini_events()])
        else:
            text = (Path(__file__).parent / 'transport_fixtures' / 'responses_text.sse').read_text()
        return httpx.Response(200, text=text, headers={'content-type': 'text/event-stream'})
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(handle))
    monkeypatch.setattr(direct, 'credentials_for', lambda provider: Credentials())
    provider = replace(PROVIDERS[kind], kind='openai', base_url='https://provider.invalid/v1')
    transport = direct.make_transport(provider, MODELS[kind], session_id='synthetic-session')
    backend = OpenAICompatBackend(provider=provider, model=MODELS[kind], system_prompt='Fixture rules',
        tools=[], permission_cb=None, profile=PROFILES['frontier'], transport=transport)
    backend.set_request_limits(context_window=context, max_output_tokens=limit)
    return backend


# DREAM-833: Gemini is no longer sent by Dream itself; it runs through Google's own program (tests/test_gemini_through_its_program_833.py).
@pytest.mark.parametrize('kind', ['anthropic', 'grok', 'machx'])
async def test_output_ceiling_in_actual_provider_http_body(kind, monkeypatch):
    requests = []
    backend = make_backend(kind, monkeypatch, requests)
    await backend._transport.open()
    try:
        payload = {'model': MODELS[kind], 'messages': [{'role': 'user', 'content': 'Fixture question'}], 'max_tokens': 32000}
        result = await backend._post_with_retry(payload)
        assert result.status_code == 200
        assert payload['max_tokens'] == 32000
        body = requests[-1]
        actual = (body['request']['generationConfig']['maxOutputTokens'] if kind == 'gemini'
                  else body['max_output_tokens'] if kind == 'grok' else body['max_tokens'])
        assert actual == 512
        assert 'context_window' not in body
    finally:
        await backend._transport.aclose()


# DREAM-833: Gemini is no longer sent by Dream itself; it runs through Google's own program (tests/test_gemini_through_its_program_833.py).
@pytest.mark.parametrize('kind', ['anthropic', 'grok', 'codex', 'machx'])
async def test_context_overflow_refused_before_any_provider_request(kind, monkeypatch):
    requests = []
    backend = make_backend(kind, monkeypatch, requests, limit=None if kind == 'codex' else 512, context=4096)
    await backend._transport.open()
    try:
        with pytest.raises(ContextOverflow):
            await backend._post_with_retry({'model': MODELS[kind], 'max_tokens': 512,
                'messages': [{'role': 'user', 'content': 'too large ' * 5000}]})
        assert requests == []
    finally:
        await backend._transport.aclose()


async def test_streaming_path_honors_same_ceiling(monkeypatch):
    requests = []
    backend = make_backend('grok', monkeypatch, requests)
    await backend._transport.open()
    try:
        async with backend._stream_with_retry({'model': MODELS['grok'], 'max_tokens': 32000,
                'messages': [{'role': 'user', 'content': 'stream fixture'}]}) as response:
            async for _ in response.aiter_lines():
                pass
        assert requests[-1]['max_output_tokens'] == 512
    finally:
        await backend._transport.aclose()


def test_instance_profile_and_limits_do_not_change_other_engines(monkeypatch):
    profile = PROFILES['frontier']
    a = SimpleNamespace(provider=PROVIDERS['grok'], model=MODELS['grok'], effort=None, profile=profile,
                        _bot_limits={'context_window': 8192, 'max_output_tokens': 512})
    b = SimpleNamespace(provider=PROVIDERS['grok'], model=MODELS['grok'], effort=None, profile=profile)
    limits = configure_bot_limits(a)
    assert a.profile.context_limit == 8192 and a.profile.output_tokens == 512
    assert b.profile is profile and PROFILES['frontier'] is profile
    assert configure_bot_limits(b) == {'context_window': None, 'max_output_tokens': None}
    assert limits == a._bot_limits
    backend = make_backend('grok', monkeypatch, [], context=8192, limit=512)
    backend.n_ctx = 4096
    backend._local_options['max_tokens'] = 99999
    assert backend._window() == 4096
    assert backend._max_tokens(100) <= 512
    assert backend._admission_limits([{'role': 'user', 'content': 'hello'}])[1] <= 512


def test_codex_output_cap_explicitly_unsupported(monkeypatch):
    with pytest.raises(ValueError, match='Codex'):
        make_backend('codex', monkeypatch, [], limit=512)


async def test_budget_thinking_never_inflates_explicit_output_cap(monkeypatch):
    requests = []
    backend = make_backend('anthropic', monkeypatch, requests, limit=512)
    backend._transport.model_card['thinking'] = 'budget'
    await backend._transport.open()
    try:
        with pytest.raises(ValueError, match='thinking cannot fit'):
            await backend._post_with_retry({'model': 'claude-haiku-4-5', 'reasoning_effort': 'high',
                'max_tokens': 32000, 'messages': [{'role': 'user', 'content': 'fixture'}]})
        assert requests == []
    finally:
        await backend._transport.aclose()


@pytest.mark.parametrize('model,effort,output,match', [
    ('claude-haiku-4-5', None, 100000, '64000'),
    ('claude-haiku-4-5', 'high', 2048, 'thinking level'),
])
def test_actual_bot_override_revalidates_saved_engine_limits(model, effort, output, match):
    profile = PROFILES['frontier']
    engine = SimpleNamespace(provider=PROVIDERS['anthropic'], model=model, effort=effort,
        profile=profile, _bot_limits={'context_window': None, 'max_output_tokens': output})
    with pytest.raises(ValueError, match=match):
        configure_bot_limits(engine)
    assert engine.profile is profile
