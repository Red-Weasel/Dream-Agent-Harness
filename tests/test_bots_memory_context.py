"""Saved Markdown reaches the next bot context; Undo retires stale contexts."""
import asyncio

import pytest

from dream.tools.bot_tools import bot_memory_save
from dream.tools.context import ToolContext, bind_context
from test_bots_host import setup, FakeEngine, action, cards, eventually  # noqa: F401


@pytest.fixture(autouse=True)
def capture_initial_prompt(monkeypatch):
    original = FakeEngine.start
    async def start(engine):
        engine.memory_tier = engine.kwargs['bot'].prompt_tier()
        await original(engine)
    monkeypatch.setattr(FakeEngine, 'start', start)


async def test_saved_note_reaches_next_queued_turn_without_interrupting_current_turn(setup):
    bot = setup.store.create('Memory keeper', '', 'claude')
    await action(setup, bot, 'can-save')
    await setup.host.send(bot.id, 'Current turn')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    original = setup.fleet[0]
    note = 'Use the agreed report headings.'
    assert note not in original.memory_tier
    context = ToolContext(store=None, working=None, browser=None, session_id='memory-fixture',
        workspace=bot.work(), bot=original.kwargs['bot'], emit=original.kwargs['emit'])
    with bind_context(context):
        saved = await bot_memory_save.handler({'text': note})
    assert not saved.get('is_error') and note in setup.store.read(bot, 'memory')
    assert not original.closed and setup.host.procs[bot.id].turn_active
    await setup.host.send(bot.id, 'Next queued turn')
    original.finish()
    await eventually(lambda: len(setup.fleet) == 2 and setup.fleet[1].prompts)
    replacement = setup.fleet[1]
    assert original.closed and note in replacement.memory_tier
    assert replacement.prompts == ['Next queued turn']
    assert len(cards(setup, bot, 'memory')) == 1
    assert setup.store.read(bot, 'memory').count(note) == 1


async def test_note_undo_retires_only_own_engine_and_preserves_held_queue(setup):
    bot, other = [setup.store.create(name, '', 'claude') for name in ('Keeper', 'Other')]
    note = 'Use landscape layout.'
    setup.store.append_memory_line(bot, note)
    await setup.host.send(bot.id, 'Active first turn')
    await setup.host.send(other.id, 'Other bot remains active')
    await eventually(lambda: len(setup.fleet) == 2 and all(engine.prompts for engine in setup.fleet))
    engines = {engine.kwargs['bot'].name: engine for engine in setup.fleet}
    original, unrelated = engines['Keeper'], engines['Other']
    assert note in original.memory_tier
    row = setup.host._log_new(bot.id, {'t': 'memory', 'text': note})
    await setup.host.send(bot.id, 'Held next turn')
    await action(setup, bot, 'memory-undo', id=row['id'])
    assert original.closed and original.cancelled == 1
    assert not unrelated.closed and setup.host.procs[other.id].turn_active
    assert note not in setup.store.read(bot, 'memory')
    assert setup.host.procs[bot.id].queue == []
    assert [entry['text'] for entry in setup.host._held[bot.id]] == ['Held next turn']
    await action(setup, bot, 'queue-send')
    await eventually(lambda: len(setup.fleet) == 3 and setup.fleet[2].prompts)
    assert note not in setup.fleet[2].memory_tier
    assert setup.fleet[2].prompts == ['Held next turn']


async def test_note_undo_still_retires_engine_if_postwrite_transcript_update_fails(setup, monkeypatch):
    bot = setup.store.create('Keeper', '', 'claude')
    note = 'Use short paragraphs.'
    setup.store.append_memory_line(bot, note)
    await setup.host.ensure_running(bot.id)
    original = setup.fleet[0]
    row = setup.host._log_new(bot.id, {'t': 'memory', 'text': note})
    update = setup.host._log_update
    def fail(bot_id, value):
        if value.get('id') == row['id']:
            raise OSError('Synthetic transcript failure')
        return update(bot_id, value)
    monkeypatch.setattr(setup.host, '_log_update', fail)
    with pytest.raises(OSError, match='Synthetic transcript'):
        await action(setup, bot, 'memory-undo', id=row['id'])
    assert note not in setup.store.read(bot, 'memory')
    assert original.closed and setup.host.procs[bot.id].instance is None


async def test_missing_note_does_not_claim_successful_deletion(setup):
    bot = setup.store.create('Keeper', '', 'claude')
    await setup.host.ensure_running(bot.id)
    row = setup.host._log_new(bot.id, {'t': 'memory', 'text': 'Already removed note.'})
    with pytest.raises(ValueError, match='no longer'):
        await action(setup, bot, 'memory-undo', id=row['id'])
    assert setup.store.read(bot, 'memory') == ''
    assert row['t'] == 'memory'


async def test_note_undo_storage_failure_never_reports_deletion(setup, monkeypatch):
    bot = setup.store.create('Keeper', '', 'claude')
    note = 'Keep this note if saving fails.'
    setup.store.append_memory_line(bot, note)
    await setup.host.ensure_running(bot.id)
    row = setup.host._log_new(bot.id, {'t': 'memory', 'text': note})
    def fail(*args):
        raise OSError('Synthetic Markdown write failure')
    monkeypatch.setattr(setup.store, 'remove_memory_line', fail)
    with pytest.raises(OSError, match='Synthetic Markdown'):
        await action(setup, bot, 'memory-undo', id=row['id'])
    assert note in setup.store.read(bot, 'memory') and row['t'] == 'memory'


async def test_save_then_undo_starts_only_one_fresh_replacement(setup):
    bot = setup.store.create('Keeper', '', 'claude')
    await action(setup, bot, 'can-save')
    await setup.host.send(bot.id, 'Current turn')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    original = setup.fleet[0]
    context = ToolContext(store=None, working=None, browser=None, session_id='memory-fixture',
        workspace=bot.work(), bot=original.kwargs['bot'], emit=original.kwargs['emit'])
    note = 'Use the agreed headings.'
    with bind_context(context):
        result = await bot_memory_save.handler({'text': note})
    assert not result.get('is_error')
    row = cards(setup, bot, 'memory')[0]
    await action(setup, bot, 'memory-undo', id=row['id'])
    await setup.host.send(bot.id, 'New owner turn')
    await eventually(lambda: len(setup.fleet) >= 2 and setup.fleet[-1].prompts)
    assert len(setup.fleet) == 2
    assert setup.fleet[-1].prompts == ['New owner turn']
    assert note not in setup.fleet[-1].memory_tier


async def test_repeated_cancel_of_undo_retains_cleanup_until_engine_closed(setup, monkeypatch):
    bot = setup.store.create('Keeper', '', 'claude')
    setup.store.append_memory_line(bot, 'Removed note.')
    await setup.host.ensure_running(bot.id)
    original = setup.fleet[0]
    row = setup.host._log_new(bot.id, {'t': 'memory', 'text': 'Removed note.'})
    entered, release = asyncio.Event(), asyncio.Event()
    stop = original.stop
    async def slow_stop(**kwargs):
        entered.set()
        await release.wait()
        await stop(**kwargs)
    monkeypatch.setattr(original, 'stop', slow_stop)
    undo = asyncio.create_task(action(setup, bot, 'memory-undo', id=row['id']))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        undo.cancel()
        await asyncio.sleep(0)
        undo.cancel()
        await asyncio.sleep(0)
        assert not undo.done() and not original.closed
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await undo
        assert original.closed and setup.host.procs[bot.id].instance is None
        assert setup.host.procs[bot.id].state == 'stopped'
        await setup.host.send(bot.id, 'After cancelled Undo')
        await eventually(lambda: len(setup.fleet) == 2 and setup.fleet[1].prompts)
        assert 'Removed note.' not in setup.fleet[1].memory_tier
    finally:
        release.set()
        await asyncio.gather(undo, return_exceptions=True)
