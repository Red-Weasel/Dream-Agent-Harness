"""Acknowledging one failed turn clears only its current attention reason."""
import pytest

from dream.core.backends.base import Event
from test_bots_host import action, eventually, setup as _setup

setup = _setup


@pytest.mark.asyncio
async def test_acknowledged_provider_failure_returns_bot_to_ready_without_dispatch(setup):
    bot = setup.store.create('Failed request fixture', '', 'claude')
    turn = await setup.host.send(bot.id, 'you there?')
    await eventually(lambda: setup.fleet and setup.fleet[-1].prompts)
    engine = setup.fleet[-1]
    engine.outputs.put_nowait(Event('error', 'Fixture Anthropic HTTP 400: schema rejected'))
    engine.outputs.put_nowait(None)
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
    assert setup.host._status(bot.id) == 'needs'
    review = await action(setup, bot, 'recovery-review', id=turn)
    before = list(engine.prompts)
    await action(setup, bot, 'recovery-dismiss', id=turn, expected_revision=review['revision'],
                 owner_note='Reviewed possible effects and left this task unfinished.', acknowledge_unfinished=True)
    assert not setup.host._recovery_pending(bot.id)
    assert setup.host._status(bot.id) == 'idle'
    assert engine.prompts == before and len(setup.fleet) == 1
    assert any('schema rejected' in str(row) for row in setup.host.messages(bot.id))
    assert setup.host._history(bot.id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('origin', ['', 'another-turn'])
async def test_leaving_one_turn_unfinished_preserves_unrelated_runtime_failure(setup, origin):
    bot = setup.store.create('Independent failure fixture', '', 'grok')
    row = setup.host._log_new(bot.id, {'t': 'msg', 'who': 'you', 'text': 'Older task',
                                      'delivery': 'failed', 'conversation': 'dm:' + bot.id})
    proc = setup.host._proc(bot)
    proc.state, proc.error, proc.error_turn = 'failed', 'Unrelated engine cleanup failure', origin
    review = await action(setup, bot, 'recovery-review', id=row['id'])
    await action(setup, bot, 'recovery-dismiss', id=row['id'], expected_revision=review['revision'],
                 owner_note='Reviewed this older task.', acknowledge_unfinished=True)
    assert not setup.host._recovery_pending(bot.id)
    assert setup.host._status(bot.id) == 'failed'
    assert proc.error == 'Unrelated engine cleanup failure'
    assert setup.fleet == []
