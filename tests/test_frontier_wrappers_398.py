"""Model-free generation wrapper contracts: no inherited cloud deadline, cancellable."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from dream.bots import setup
from dream.bots.store import Bot
from dream.core import moe, side_question
from dream.core.council_config import parse_config
from dream.core.providers import Provider


@pytest.fixture
def deadlines(monkeypatch):
    """Make old 90/120 second cutoffs observable without waiting minutes."""
    seen = []
    timeout, wait_for = asyncio.timeout, asyncio.wait_for

    def accelerated(seconds):
        seen.append(seconds)
        return timeout(.001 if seconds is not None and seconds >= 90 else seconds)

    async def accelerated_wait(awaitable, timeout):
        seen.append(timeout)
        return await wait_for(awaitable, .001 if timeout is not None and timeout >= 90 else timeout)

    monkeypatch.setattr(asyncio, 'timeout', accelerated)
    monkeypatch.setattr(asyncio, 'wait_for', accelerated_wait)
    return seen


async def _invoke(kind, key, monkeypatch, body, **options):
    if kind == 'setup':
        bot = Bot('aabbccddeeff', 'Fixture', engine=key, model='fixture')
        async def drafter(*args, **kwargs):
            await body()
            return {'instructions': 'Fixture', 'routines': [], 'skills': []}
        return await setup.draft_setup(bot, 'Draft', current_instructions='', drafter=drafter, **options)
    if kind == 'side':
        provider = Provider(key, 'Fixture', 'openai', base_url='https://fixture.invalid/v1', default_api_key='fixture')
        engine = SimpleNamespace(provider=provider, backend=SimpleNamespace(), model='fixture', session_id='fixture')
        @asynccontextmanager
        async def lease(*args, **kwargs):
            yield {'sent': False, 'complete': False}
        monkeypatch.setattr(side_question, 'request_lease', lease)
        async def handler(request):
            await body()
            return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {'content': 'done'}}]})
        return await side_question.complete(engine, {'messages': []}, transport=httpx.MockTransport(handler), **options)
    async def advisor(*args, **kwargs):
        await body()
        return 'done'
    for name in ('_consult_cli', '_consult_anthropic', '_consult_openai'):
        monkeypatch.setattr(moe, name, advisor)
    if kind == 'council':
        return await moe.council([key], 'Fixture', **options)
    return await moe.consult_advisor(key, 'Fixture', **options)


CASES = [(kind, key) for kind in ('side', 'advisor', 'council')
         for key in ('anthropic', 'codex', 'grok', 'gemini', 'openai', 'xai', 'antigravity', 'copilot')]
CASES += [('setup', key) for key in ('claude', 'codex', 'grok', 'gemini', 'copilot')]


@pytest.mark.parametrize('kind,key', CASES)
async def test_frontier_default_survives_old_cutoff(kind, key, monkeypatch, deadlines):
    monkeypatch.delenv('DREAM_COUNCIL_TIMEOUT', raising=False)
    async def finish():
        await asyncio.sleep(.01)
    result = await _invoke(kind, key, monkeypatch, finish)
    assert 'unavailable' not in str(result)
    assert deadlines and all(value is None for value in deadlines)


@pytest.mark.parametrize('kind,key', [('side', 'openai'), ('setup', 'claude'), ('advisor', 'codex'), ('council', 'grok')])
async def test_unlimited_request_still_cancels(kind, key, monkeypatch):
    monkeypatch.delenv('DREAM_COUNCIL_TIMEOUT', raising=False)
    entered, stopped = asyncio.Event(), asyncio.Event()
    async def hold():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
    task = asyncio.create_task(_invoke(kind, key, monkeypatch, hold))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()


@pytest.mark.parametrize('kind,key', [('side', 'openai'), ('setup', 'claude'), ('advisor', 'codex'), ('council', 'grok')])
async def test_explicit_deadline_is_enforced(kind, key, monkeypatch):
    stopped = asyncio.Event()
    async def hold():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
    if kind in ('advisor', 'council'):
        result = await _invoke(kind, key, monkeypatch, hold, timeout=.01)
        assert 'TimeoutError' in str(result)
    else:
        with pytest.raises(TimeoutError):
            await _invoke(kind, key, monkeypatch, hold, timeout=.01)
    assert stopped.is_set()


@pytest.mark.parametrize('kind,key,expected', [('side', 'machx', 120), ('setup', 'local', 120), ('advisor', 'machx', 90)])
async def test_local_default_remains_bounded(kind, key, expected, monkeypatch, deadlines):
    monkeypatch.delenv('DREAM_COUNCIL_TIMEOUT', raising=False)
    async def finish():
        pass
    await _invoke(kind, key, monkeypatch, finish)
    assert expected in deadlines


def test_council_omitted_config_is_inherited_but_saved_number_preserved():
    data = {'orchestrator': 'codex', 'advisors': ['anthropic']}
    assert parse_config(data).timeout_seconds is None
    assert parse_config({**data, 'timeout_seconds': None}).timeout_seconds is None
    assert parse_config({**data, 'timeout_seconds': 90}).timeout_seconds == 90
    assert moe.MoeConfig('codex', ['anthropic']).timeout_seconds is None


async def test_council_explicit_environment_deadline(monkeypatch):
    monkeypatch.setenv('DREAM_COUNCIL_TIMEOUT', '.01')
    async def hold():
        await asyncio.Event().wait()
    assert 'TimeoutError' in await _invoke('advisor', 'codex', monkeypatch, hold)


@pytest.mark.parametrize('key', ['anthropic', 'codex', 'grok', 'gemini', 'openai', 'copilot', 'machx'])
def test_review_default_and_explicit_deadlines(key, monkeypatch):
    from dream.core.evaluator import ReviewSettings
    from dream.core.providers import get_provider
    monkeypatch.delenv('DREAM_EVALUATOR_TIMEOUT', raising=False)
    engine = SimpleNamespace(provider=get_provider(key), model='fixture')
    expected = 120.0 if key == 'machx' else None
    assert ReviewSettings.resolve(engine, role=None).timeout == expected
    assert ReviewSettings(engine.provider, engine.model).timeout == expected
    assert ReviewSettings.resolve(engine, role=None, timeout=27).timeout == 27
    monkeypatch.setenv('DREAM_EVALUATOR_TIMEOUT', '31')
    assert ReviewSettings.resolve(engine, role=None).timeout == 31


@pytest.mark.parametrize('value', [True, False, 0, -1, float('inf'), float('nan')])
async def test_bad_side_deadline_never_dispatches(value):
    provider = Provider('openai', 'Fixture', 'openai', base_url='https://fixture.invalid/v1', default_api_key='fixture')
    engine = SimpleNamespace(provider=provider, backend=SimpleNamespace(), model='fixture', session_id='fixture')
    async def forbidden(request):
        pytest.fail('Malformed deadline reached provider')
    with pytest.raises(ValueError):
        await side_question.complete(engine, {'messages': []}, timeout=value, transport=httpx.MockTransport(forbidden))


@pytest.mark.parametrize('scope', ['side', 'goal'])
async def test_http_generation_unlimited_but_connection_bounded(scope, monkeypatch, deadlines):
    from dream.core import session_goal
    from dream.core.evaluator import ReviewSettings
    monkeypatch.delenv('DREAM_LLM_READ_TIMEOUT_S', raising=False)
    provider = Provider('openai', 'Fixture', 'openai', 'https://fixture.invalid/v1', default_api_key='fixture')
    engine = SimpleNamespace(provider=provider, model='fixture', session_id='fixture', backend=SimpleNamespace())
    monkeypatch.setattr(ReviewSettings, 'resolve', lambda engine, **_: ReviewSettings(provider, 'fixture'))
    async def handler(request):
        assert request.extensions['timeout'] == {'connect': 15.0, 'read': None, 'write': None, 'pool': 15.0}
        await asyncio.sleep(.01)
        answer = 'done' if scope == 'side' else '{"verdict":"met","reason":"fixture evidence"}'
        return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {'content': answer}}]})
    transport = httpx.MockTransport(handler)
    if scope == 'side':
        assert (await side_question.complete(engine, {'messages': []}, transport=transport))['answer'] == 'done'
    else:
        assert (await session_goal.evaluate_goal(engine, 'fixture', [], transport=transport))['verdict'] == 'met'
    assert deadlines == [None]


@pytest.mark.parametrize('cancel', [True, False])
async def test_reviewer_deadline_and_stop_close_backend(cancel):
    from dream.core.evaluator import collect_review
    entered, closed = asyncio.Event(), asyncio.Event()
    class Backend:
        async def connect(self):
            pass
        async def ask(self, prompt):
            entered.set()
            await asyncio.Event().wait()
            yield  # generator is never reached
        async def disconnect(self):
            closed.set()
    task = asyncio.create_task(collect_review(Backend(), 'fixture', None if cancel else .01))
    await asyncio.wait_for(entered.wait(), 1)
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
        await task
    assert closed.is_set()
