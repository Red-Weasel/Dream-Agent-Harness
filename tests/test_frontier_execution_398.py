"""Frontier execution parity without weakening local lanes or owner controls."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from dream.core import profiles
from test_parallel_subagents import _backend_for, _Meter, _round, _task, _tool_msgs
from test_schema_deferral import _FakeClient, _text_round


@pytest.mark.asyncio
@pytest.mark.parametrize('key', ['anthropic', 'codex', 'gemini', 'grok', 'openai', 'xai'])
async def test_five_frontier_tasks_overlap_and_keep_paired_results(key, monkeypatch):
    backend = _backend_for(key)
    meter = _Meter()
    monkeypatch.setattr(backend, '_run_subagent', meter.run)
    backend._client = _FakeClient([
        _round([_task(f'c{i}', f'job{i}') for i in range(5)]), _text_round('done')])
    events = [event async for event in backend.ask('Launch five independent researchers')]
    assert meter.peak == 5
    assert [m['tool_call_id'] for m in _tool_msgs(backend)] == [f'c{i}' for i in range(5)]
    assert not any(event.kind == 'error' for event in events)


@pytest.mark.parametrize('key', ['anthropic', 'codex', 'gemini', 'grok', 'openai', 'xai'])
def test_frontier_profiles_have_no_inherited_generation_deadlines(key, monkeypatch):
    monkeypatch.setattr(profiles, 'read_settings', lambda: {})
    for env, _ in profiles.PROFILE_ENVS.values():
        monkeypatch.delenv(env, raising=False)
    provider = SimpleNamespace(key=key, base_url='https://api.example.com/v1')
    profile = profiles.resolve_profile(provider, 'balanced', model='fixture')
    assert profile.subagent_timeout_s is None
    assert profile.idle_timeout_s is None
    explicit = profiles.resolve_profile(provider, 'balanced', model='fixture',
        overrides={'subagent_timeout_s': .2, 'idle_timeout_s': .3})
    assert explicit.subagent_timeout_s == .2
    assert explicit.idle_timeout_s == .3


def test_local_profile_deadlines_and_serial_lane_are_preserved(monkeypatch):
    monkeypatch.setattr(profiles, 'read_settings', lambda: {})
    provider = SimpleNamespace(key='machx', base_url='http://127.0.0.1:11435/v1')
    assert profiles.resolve_profile(provider, 'lean').subagent_timeout_s == 1200
    assert not _backend_for('machx').concurrent_tasks()
    local_api = _backend_for('openai')
    local_api.provider.base_url = 'http://localhost:11435/v1'
    assert not local_api.concurrent_tasks()


def test_no_deadline_worker_checkpoint_survives_reopen_pause_and_stop(tmp_path):
    from dream.core.worker_checkpoints import WorkerJournal, WorkerCheckpointError
    from test_worker_checkpoints import SESSION, RUN, BINDING, SNAPSHOT
    with WorkerJournal(tmp_path, SESSION, RUN, create=True) as journal:
        journal.create(deepcopy(BINDING), deepcopy(SNAPSHOT), deadline_ns=None, max_rounds=3)
        state = journal.inspect()
        journal.request_started(now_ns=state['last_clock_ns'] + 1)
        journal.settle(SNAPSHOT)
        journal.control('paused')
        journal.control('running')
    with WorkerJournal(tmp_path, SESSION, RUN) as journal:
        assert journal.inspect()['deadline_ns'] is None
        journal.resume(deepcopy(BINDING), now_ns=journal.inspect()['last_clock_ns'] + 10**15)
        journal.control('stopped')
        with pytest.raises(WorkerCheckpointError):
            journal.request_started(now_ns=journal.inspect()['last_clock_ns'] + 1)


@pytest.mark.asyncio
async def test_concurrent_task_model_choices_are_isolated_and_do_not_replace_saved_role(monkeypatch):
    import asyncio
    from dream.core import settings
    backend = _backend_for('anthropic')
    observed = []
    monkeypatch.setattr(settings, 'role_model', lambda role, provider: 'saved-model')

    async def run(role, prompt):
        first = backend._role_model(role)
        await asyncio.sleep(.01)
        observed.append((prompt, first, backend._role_model(role)))
        return prompt, False

    monkeypatch.setattr(backend, '_run_subagent', run)
    calls = []
    for i, model in enumerate(['claude-fable-5-1', 'claude-opus-5-5']):
        call = list(_task(f'm{i}', str(i)))
        call[2]['model'] = model
        calls.append(tuple(call))
    backend._client = _FakeClient([_round(calls), _text_round('done')])
    [event async for event in backend.ask('Use both models')]
    assert sorted(observed) == [('0', 'claude-fable-5-1', 'claude-fable-5-1'),
                                ('1', 'claude-opus-5-5', 'claude-opus-5-5')]
    assert backend._role_model('worker') == 'saved-model'
    assert 'model' in backend._task_schema()['function']['parameters']['properties']


@pytest.mark.asyncio
async def test_invalid_task_model_refused_before_launch(monkeypatch):
    backend = _backend_for('anthropic')
    async def forbidden(*args, **kwargs):
        pytest.fail('Invalid model must not launch a worker')
    monkeypatch.setattr(backend, '_run_subagent', forbidden)
    text, failed = await backend._exec_tool('task', {'subagent_type': 'worker', 'prompt': 'x', 'model': '\nforeign'})
    assert failed and 'nothing was sent' in text


@pytest.mark.asyncio
async def test_disabled_cli_idle_timer_remains_cancellable(monkeypatch):
    import asyncio
    from dream.core.backends.cli_agent import CliAgentBackend
    backend = object.__new__(CliAgentBackend)
    backend.idle_timeout = None
    reader = asyncio.StreamReader()
    task = asyncio.create_task(backend._read_stdout(SimpleNamespace(stdout=reader)))
    await asyncio.sleep(.01)
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_explicit_profile_idle_limit_reaches_shared_transport(monkeypatch):
    import httpx
    from dataclasses import replace
    from dream.core.backends.transports.base import Transport
    class ObservedTransport(Transport):
        timeout = httpx.Timeout(None, connect=15, pool=15)
        async def open(self):
            self.observed_read = self.timeout.read
        async def aclose(self):
            pass
    monkeypatch.delenv('DREAM_LLM_READ_TIMEOUT_S', raising=False)
    transport = ObservedTransport()
    backend = _backend_for('anthropic')
    backend._transport = transport
    backend.profile = replace(profiles.PROFILES['frontier'], idle_timeout_s=.3)
    await backend.connect()
    assert transport.observed_read == .3
    assert backend.transport_status()['read_timeout_s'] == .3


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['custom', 'thorough', 'quick', 'balanced'])
@pytest.mark.parametrize('lead, worker, limit', [
    ('claude-haiku-4-5', 'claude-opus-5-5', 128000),
    ('claude-opus-5-5', 'claude-haiku-4-5', 64000),
])
async def test_selected_worker_uses_its_own_output_cap_in_generation_and_admission(lead, worker, limit, mode, monkeypatch):
    from dataclasses import replace
    from dream import config
    from dream.core.backends.transports.anthropic import AnthropicMessagesTransport
    from dream.core.backends.direct import anthropic_model_card
    import httpx
    backend = _backend_for('anthropic')
    backend.model = lead
    backend.n_ctx = 1000000
    backend.profile = replace(profiles.PROFILES['frontier'], output_tokens=250000)
    backend._transport = AnthropicMessagesTransport(model_card=anthropic_model_card(lead), timeout=httpx.Timeout(None))
    backend._transport.model_card_resolver = anthropic_model_card
    monkeypatch.setattr(config, 'MAX_OUTPUT_TOKENS', 250000)
    backend._local_options = {'max_tokens': 250000}
    backend.set_performance_mode(mode)
    await backend.prepare_user_turn()
    limit = min(limit, {'quick': 2048, 'balanced': 8192}.get(mode, limit))
    assert backend._max_tokens(0, window=1000000, model=worker) == limit
    assert backend._admission_limits([], window=1000000, model=worker)[1] == limit


def test_swarm_allows_five_same_provider_workers_under_reviewed_limits(tmp_path):
    from test_mission_swarm_store import initialize, task
    store, _ = initialize(tmp_path, [task(i) for i in range(1, 6)], concurrency=5, provider_limit=5)
    assert all(store.reserve_task(i) is not None for i in range(1, 6))
    assert store.snapshot()['active_workers'] == 5
