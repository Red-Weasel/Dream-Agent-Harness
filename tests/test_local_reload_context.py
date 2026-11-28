"""An open conversation follows the capacity of a reloaded local model.

All engine replies are in-memory HTTP fixtures; no model or server is started.
"""

from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.engine import Engine
from dream.core.profiles import PROFILES
from dream.core.providers import PROVIDERS
from dream.local import machx
from dream.tui.app import App


@pytest.fixture
def local_session(monkeypatch):
    monkeypatch.delenv('DREAM_MACHX_SESSION_OPTIONS', raising=False)
    monkeypatch.delenv('DREAM_MACHX_CTX', raising=False)

    def make(initial=500_000, loaded=250_000, *, cap=None, routed=False):
        model = 'Fixture-Local'
        provider = replace(PROVIDERS['machx'], base_url='http://fixture.invalid/v1')
        profile = replace(PROFILES['balanced'], context_limit=cap)
        backend = OpenAICompatBackend(
            provider=provider, model=model, system_prompt='Preserve owner instructions.',
            tools=[], permission_cb=None, profile=profile,
        )
        backend.n_ctx = initial
        backend._server_props_model = model
        backend._server_props = {'default_generation_settings': {'n_ctx': initial}}
        backend.messages.extend([
            {'role': 'user', 'content': 'Continue the unfinished review.'},
            {'role': 'assistant', 'content': 'The existing results must survive the reload.'},
        ])
        requests = []
        state = {'status': 200, 'props': None, 'model_calls': 0, 'later_models_status': 200}

        def serve(request):
            requests.append(request)
            if request.url.path == '/v1/models':
                state['model_calls'] += 1
                if state['model_calls'] > 1 and state['later_models_status'] != 200:
                    return httpx.Response(state['later_models_status'], json={})
                models = ['Default-Other', model] if routed else [model]
                return httpx.Response(200, json={'data': [{'id': m} for m in models]})
            if request.url.path == '/props':
                capacity = loaded if not routed or request.url.params.get('model') == model else 800_000
                return httpx.Response(state['status'], json=(state['props'] if state['props'] is not None
                                                           else {'default_generation_settings': {'n_ctx': capacity}}))
            pytest.fail(f'Unexpected request: {request.method} {request.url.path}')

        backend._client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
        engine = object.__new__(Engine)
        engine.provider, engine.model, engine.profile = provider, model, profile
        engine.backend, engine.session_id = backend, 'fixture-local-reload'
        engine.set_model = AsyncMock(side_effect=AssertionError('Same-model reload must retain the conversation'))
        app = object.__new__(App)
        app.engine, app.model = engine, model
        app.renderer = SimpleNamespace(system=Mock(), error=Mock())
        app.bus = SimpleNamespace(publish=Mock())
        app._studio_session_info = lambda: {'context': engine.context_settings_status()}
        monkeypatch.setattr(machx, 'served_model_id', lambda: 'Default-Other' if routed else model)
        return app, backend, requests, state

    return make


@pytest.mark.parametrize(('initial', 'loaded', 'cap'), [
    (500_000, 250_000, None),
    (250_000, 500_000, None),
    (500_000, 250_000, 100_000),
])
async def test_same_model_reload_refreshes_window_and_status_without_replacing_history(local_session, initial, loaded, cap):
    app, backend, requests, _ = local_session(initial, loaded, cap=cap)
    history, before = backend.messages, json.dumps(backend.messages)
    try:
        assert await app._follow_local_model()
        assert backend.n_ctx == loaded
        assert backend._window() == (min(loaded, cap) if cap is not None else loaded)
        status = app.engine.context_settings_status()
        assert status['capacity'] == loaded
        assert status['window'] == (min(loaded, cap) if cap is not None else loaded)
        assert backend.messages is history and json.dumps(history) == before
        app.engine.set_model.assert_not_awaited()
        assert any(request.url.path == '/props' for request in requests)
    finally:
        await backend._client.aclose()


async def test_selected_model_capacity_stays_scoped_when_model_list_becomes_unavailable(local_session):
    app, backend, requests, state = local_session(routed=True)
    state['later_models_status'] = 503
    try:
        assert await app._follow_local_model()
        assert backend._window() == 250_000
        assert app.engine.model == 'Fixture-Local'
        assert all(request.url.params.get('model') == 'Fixture-Local'
                   for request in requests if request.url.path == '/props')
    finally:
        await backend._client.aclose()


async def test_reloaded_window_changes_real_phase_compaction_boundary(local_session):
    app, backend, _, _ = local_session()
    head = dict(backend.messages[0])
    owner = dict(backend.messages[1])
    backend.messages[:] = [head, owner]
    for index in range(12):
        call_id = f'fixture-result-{index}'
        backend.messages.extend([
            {'role': 'assistant', 'content': '', 'tool_calls': [
                {'id': call_id, 'type': 'function',
                 'function': {'name': 'read_file', 'arguments': '{"path":"fixture.txt"}'}}]},
            {'role': 'tool', 'tool_call_id': call_id, 'content': 'Completed inspection output. ' * 2_200},
        ])
    backend.messages.append({'role': 'user', 'content': 'Continue with the next phase.'})
    before = json.dumps(backend.messages)
    fill = backend._ctx_fill()
    assert 125_000 < fill < 250_000
    observations = []
    backend.runtime_meter = SimpleNamespace(record=lambda event, **data: observations.append((event, data)))
    backend._context_overflow = 'compact'
    try:
        backend._phase_reset_pending = True
        assert backend._phase_reset() == []
        assert observations[-1] == ('phase_boundary', {
            'compacted': False, 'fill': fill, 'window': 500_000, 'threshold': 0.5,
        })
        assert json.dumps(backend.messages) == before

        assert await app._follow_local_model()
        assert json.dumps(backend.messages) == before
        backend._phase_reset_pending = True
        events = backend._phase_reset()

        phase = next(data for event, data in reversed(observations) if event == 'phase_boundary')
        compact = next(data for event, data in reversed(observations) if event == 'compaction')
        assert phase['compacted'] is True and phase['window'] == 250_000
        assert compact['source'] == 'phase' and compact['window'] == 250_000
        assert compact['elided'] > 0 and compact['after'] < compact['before']
        assert any(event.kind == 'system' and 'compacted' in event.data for event in events)
        assert backend.messages[0] == head and owner in backend.messages
        assert {'role': 'user', 'content': 'Continue with the next phase.'} in backend.messages
    finally:
        await backend._client.aclose()


async def test_refresh_discards_worker_capacity_cache_even_when_lead_capacity_is_unchanged(local_session):
    app, backend, _, _ = local_session(initial=250_000, loaded=250_000)
    backend._routed_props_cache['Fixture-Worker'] = {'default_generation_settings': {'n_ctx': 500_000}}
    try:
        assert await app._follow_local_model()
        assert backend._window() == 250_000
        assert backend._routed_props_cache == {}
    finally:
        await backend._client.aclose()


async def test_reload_of_selected_model_uses_its_own_capacity_on_shared_endpoint(local_session):
    app, backend, requests, _ = local_session(routed=True)
    history, before = backend.messages, json.dumps(backend.messages)
    try:
        assert await app._follow_local_model()
        assert backend._window() == 250_000
        assert app.engine.context_settings_status()['capacity'] == 250_000
        assert app.model == app.engine.model == backend.model == 'Fixture-Local'
        assert backend.messages is history and json.dumps(history) == before
        app.engine.set_model.assert_not_awaited()
        assert any(request.url.path == '/props' and request.url.params.get('model') == 'Fixture-Local'
                   for request in requests)
    finally:
        await backend._client.aclose()


@pytest.mark.parametrize(('status', 'props'), [
    (503, {}),
    (200, {'default_generation_settings': {'n_ctx': '250000'}}),
    (200, {'default_generation_settings': {'n_ctx': True}}),
    (200, {}),
])
async def test_unverified_reload_blocks_request_and_recovers_without_stale_launch_fallback(
        local_session, monkeypatch, status, props):
    app, backend, _, state = local_session()
    history, before = backend.messages, json.dumps(backend.messages)
    # The original launch environment survives a sidebar reload in this process.
    monkeypatch.setenv('DREAM_MACHX_CTX', '500000')
    state.update(status=status, props=props)
    try:
        assert await app._follow_local_model() is False
        app.renderer.error.assert_called()
        assert backend.messages is history and json.dumps(history) == before
        app.engine.set_model.assert_not_awaited()
        state.update(status=200, props={'default_generation_settings': {'n_ctx': 250_000}})
        assert await app._follow_local_model() is True
        assert backend._window() == 250_000
        assert app.engine.context_settings_status()['capacity'] == 250_000
        assert backend.messages is history and json.dumps(history) == before
    finally:
        await backend._client.aclose()
