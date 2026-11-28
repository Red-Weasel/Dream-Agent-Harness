"""Host dispatch attribution, interrupted observation and owned-write cleanup."""
import asyncio
import threading
import uuid

import httpx
import pytest

from dream.bots.host import BotHost
from dream.core.backends.base import Event
from dream.telemetry.turn import TurnTiming
from test_bots_host import setup, eventually


def test_computer_initialization_keeps_new_bots_root_private(setup):
    assert setup.store.root().stat().st_mode & 0o077 == 0


def client(server):
    server.port = 8123
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1:8123')


async def usage(setup):
    async with client(setup.server) as c:
        return await c.get('/api/usage', headers={'X-Dream-Token': setup.server.token})


async def test_real_dispatch_attribution_unknown_and_explicit_zero(setup):
    first = setup.store.create('First', '', 'grok')
    second = setup.store.create('Second', '', 'claude')
    await setup.host.send(first.id, 'Known report')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    timing = setup.fleet[0].turn_timing = TurnTiming()
    timing.configure({'provider': 'grok', 'model': 'fixture'})
    timing.request(.1, usage={'prompt_tokens': 0, 'completion_tokens': 3})
    setup.fleet[0].finish()
    await eventually(lambda: not setup.host.procs[first.id].turn_active)
    await setup.host.send(second.id, 'No reported usage')
    await eventually(lambda: len(setup.fleet) == 2 and setup.fleet[1].prompts)
    setup.fleet[1].finish()
    await eventually(lambda: not setup.host.procs[second.id].turn_active)
    response = await usage(setup)
    assert response.status_code == 200
    result = response.json()
    assert result['totals']['runs'] == 2 and result['totals']['unknown_runs'] == 1
    groups = {g['bot_id']: g for g in result['groups']}
    assert groups[first.id]['provider'] == 'grok'
    assert groups[first.id]['tokens']['input_tokens'] == 0
    assert groups[first.id]['tokens']['output_tokens'] == 3
    assert groups[second.id]['tokens']['input_tokens'] is None
    assert all('usage_run_id' in row for bot in (first, second) for row in setup.host.messages(bot.id) if row.get('who') == 'you')
    assert not any('Known report' in str(row) for row in result['recent'])


async def test_stop_waits_for_owned_observation_then_records_stopped(setup, monkeypatch):
    bot = setup.store.create('Worker', '', 'grok')
    await setup.host.send(bot.id, 'Start')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    timing = setup.fleet[0].turn_timing = TurnTiming()
    timing.request(.1, usage={'prompt_tokens': 9, 'completion_tokens': 1})
    entered, release = threading.Event(), threading.Event()
    original = setup.host.usage.update
    writes = []
    def slow_update(*args):
        entered.set()
        assert release.wait(2)
        original(*args)
        writes.append('update')
    monkeypatch.setattr(setup.host.usage, 'update', slow_update)
    setup.fleet[0].outputs.put_nowait(Event('stats', {}))
    await eventually(entered.is_set)
    stopped = asyncio.create_task(setup.host.stop_turn(bot.id))
    await asyncio.sleep(.02)
    assert not stopped.done()
    release.set()
    await asyncio.wait_for(stopped, 3)
    result = (await usage(setup)).json()
    assert writes == ['update']
    assert result['recent'][0]['status'] == 'stopped'
    assert result['recent'][0]['tokens']['input_tokens'] == 9
    assert not setup.host.procs[bot.id].turn_active


@pytest.mark.parametrize('interruption', ['stop_before_ask', 'ask_preflight_failure'])
async def test_undispatched_request_never_copies_previous_usage(setup, monkeypatch, interruption):
    bot = setup.store.create('Worker', '', 'grok')
    await setup.host.send(bot.id, 'First turn')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    engine = setup.fleet[0]
    timing = engine.turn_timing = TurnTiming()
    timing.request(.1, usage={'prompt_tokens': 19, 'completion_tokens': 7})
    engine.finish()
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
    if interruption == 'stop_before_ask':
        entered, release = threading.Event(), threading.Event()
        original = setup.host.usage.start
        def held_start(*args):
            entered.set()
            assert release.wait(3)
            return original(*args)
        monkeypatch.setattr(setup.host.usage, 'start', held_start)
        await setup.host.send(bot.id, 'Not sent')
        await eventually(entered.is_set)
        stopped = asyncio.create_task(setup.host.stop_turn(bot.id))
        try:
            await asyncio.sleep(.02)
            assert not stopped.done()
        finally:
            release.set()
        await asyncio.wait_for(stopped, 3)
        status = 'stopped'
    else:
        called = asyncio.Event()
        async def failed_preflight(prompt):
            called.set()
            raise RuntimeError('Engine unavailable before request setup')
            yield  # Preserve the actual Engine.ask async iterator interface.
        monkeypatch.setattr(engine, 'ask', failed_preflight)
        await setup.host.send(bot.id, 'Not sent')
        await asyncio.wait_for(called.wait(), 3)
        await eventually(lambda: not setup.host.procs[bot.id].turn_active)
        status = 'failed'
    assert engine.prompts == ['First turn']
    result = setup.host.usage.snapshot()
    row = next(r for r in result['recent'] if r['status'] == status)
    assert row['tokens']['input_tokens'] is None
    assert row['tokens']['output_tokens'] is None
    assert result['totals']['tokens']['input_tokens'] == 19
    assert result['totals']['tokens']['output_tokens'] == 7


async def test_restart_marks_incomplete_run_interrupted_without_replay(setup):
    ledger = await asyncio.to_thread(setup.host._ensure_usage)
    run_id = str(uuid.uuid4())
    ledger.start(run_id, 'old-bot', 'grok', 'fixture')
    new = BotHost(setup.store, setup.server, engines=setup.engines, apps=lambda: {})
    try:
        result = await asyncio.to_thread(new._usage_snapshot)
        assert result['recent'][0]['status'] == 'interrupted'
        assert result['recent'][0]['tokens']['input_tokens'] is None
        assert not new.procs and not setup.fleet
    finally:
        await new.stop()


async def test_damaged_usage_never_blocks_dispatch_or_invents_counts(setup):
    path = setup.store.root() / 'usage.sqlite3'
    path.write_bytes(b'not a database')
    before = path.read_bytes()
    response = await usage(setup)
    assert response.status_code == 503 and 'unchanged' in response.json()['error']
    bot = setup.store.create('Worker', '', 'grok')
    await setup.host.send(bot.id, 'Allowed work')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    setup.fleet[0].finish()
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
    assert path.read_bytes() == before
    assert sum('Usage observations are unavailable' in r.get('text', '') for r in setup.host.messages(bot.id)) == 1


async def test_usage_is_owner_authenticated_and_no_query_token(setup):
    async with client(setup.server) as c:
        assert (await c.get('/api/usage')).status_code == 401
        assert (await c.get('/api/usage', params={'token': setup.server.token})).status_code == 401
        assert (await c.get('/api/usage', headers={'X-Dream-Token': setup.server.token,
            'Origin': 'https://foreign.invalid'})).status_code == 403
