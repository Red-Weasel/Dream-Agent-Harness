"""Shared desktop accounts remain selected for secondary requests, with no real accounts."""
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from dream.core import evaluator, session_goal, side_question
from dream.core.providers import get_provider


class Wire:
    def __init__(self, content='Bounded answer'):
        self.payloads = []
        self.content = content
        self.closed = False

    async def open(self):
        pass

    async def post(self, payload):
        self.payloads.append(payload)
        return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {
            'role': 'assistant', 'content': self.content}}], 'usage': {'prompt_tokens': 80}})

    async def aclose(self):
        self.closed = True


@pytest.fixture
def shared(monkeypatch, tmp_path):
    def build(provider='anthropic'):
        from dream.core.backends.direct import direct_model_choices
        definition = replace(get_provider(provider), kind='openai', cli_cmd=None)
        definition.api_key = Mock(side_effect=AssertionError('Shared accounts must not read an API key'))
        model = direct_model_choices(provider)[0]['id']
        backend = SimpleNamespace(messages=[{'role': 'system', 'content': 'Pinned prefix'},
                                            {'role': 'user', 'content': 'Owner task'}],
                                  _request_tools=lambda: [], _inspect_notes={})
        return SimpleNamespace(provider=definition, model=model, backend=backend, shared_signin=True,
                               session_id='fixture-shared', runtime_meter=None, profile=None,
                               workspace=tmp_path)
    return build


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['anthropic', 'codex'])
@pytest.mark.parametrize('scope', ['btw', 'handoff'])
async def test_side_and_summary_preserve_prefix_and_subscription(shared, monkeypatch, provider, scope):
    engine = shared(provider)
    wire = Wire()
    made = []
    def factory(provider, model, **options):
        made.append((provider.key, model, options))
        return wire
    monkeypatch.setattr('dream.core.backends.direct.make_transport', factory)
    original = json.dumps(engine.backend.messages)
    payload = side_question.prefix(engine)
    payload['messages'].append({'role': 'user', 'content': 'Side or summary request'})
    result = await side_question.complete(engine, payload, scope=scope)
    assert result['answer'] == 'Bounded answer' and wire.closed
    assert made == [(provider, engine.model, {'session_id': engine.session_id})]
    assert wire.payloads[0]['tool_choice'] == 'none'
    assert wire.payloads[0]['messages'][0]['content'] == 'Pinned prefix'
    assert json.dumps(engine.backend.messages) == original
    engine.provider.api_key.assert_not_called()


@pytest.mark.parametrize('provider', ['anthropic', 'codex'])
def test_review_and_optimizer_use_shared_transport(shared, monkeypatch, provider):
    engine = shared(provider)
    wire = Wire()
    made = []
    def factory(provider, model, **options):
        made.append((provider.key, model))
        return wire
    monkeypatch.setattr('dream.core.backends.direct.make_transport', factory)
    for role in ('reviewer', None):
        settings = evaluator.ReviewSettings.resolve(engine, role=role)
        assert settings.shared_signin and settings.provider.kind == 'openai'
        backend = evaluator.review_backend(settings, [], 'Independent request', engine.workspace)
        assert backend._transport is wire
        assert backend.model == engine.model
    assert made == [(provider, engine.model)] * 2
    engine.provider.api_key.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['anthropic', 'codex'])
async def test_goal_uses_shared_account_without_raw_endpoint(shared, monkeypatch, provider):
    engine = shared(provider)
    wire = Wire(json.dumps({'verdict': 'met', 'reason': 'The transcript shows the required test.'}))
    monkeypatch.setattr('dream.core.backends.direct.make_transport', lambda *a, **kw: wire)
    result = await session_goal.evaluate_goal(engine, 'Tests pass', [{'role': 'assistant', 'content': 'Tests pass.'}])
    assert result['verdict'] == 'met' and wire.closed
    assert wire.payloads[0]['tools'] == [] and wire.payloads[0]['tool_choice'] == 'none'
    engine.provider.api_key.assert_not_called()


@pytest.mark.asyncio
async def test_account_route_auth_origin_limit_and_secret_error(monkeypatch, tmp_path):
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    class Accounts:
        calls = []
        async def snapshot(self):
            return {'accounts': [], 'api_keys': []}
        async def control(self, payload):
            self.calls.append(payload)
            raise ValueError('Internal untrusted details')
        async def close(self):
            pass
    service = Accounts()
    server = StudioServer(EventBus())
    server._studio_accounts = service
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1') as client:
        auth = {'x-dream-token': server.token}
        assert (await client.get('/api/accounts')).status_code == 401
        assert (await client.post('/api/accounts', headers={**auth, 'origin': 'https://other.invalid'}, json={})).status_code == 403
        assert (await client.post('/api/accounts', headers=auth, content='x' * 32769)).status_code == 413
        assert not service.calls
        assert (await client.get('/api/accounts', headers=auth)).json() == {'accounts': [], 'api_keys': []}
        result = await client.post('/api/accounts', headers=auth, json={'action': 'api_key_save', 'key': 'fixture-private-key'})
        assert result.status_code == 400 and 'fixture-private-key' not in result.text and 'untrusted' not in result.text
        assert result.headers['cache-control'] == 'no-store'
    await server.stop()
