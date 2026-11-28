"""Normal handled tool errors and interrupted handler attempts have different outcomes."""
import pytest

from test_bots_host import action, eventually, setup as _setup

setup = _setup


async def test_handled_tool_error_does_not_interrupt_successful_turn_or_queued_work(setup):
    bot = setup.store.create('Handled error fixture', '', 'claude')
    turn = await setup.host.send(bot.id, 'Read the correct file and finish')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    callback = setup.fleet[0]._bot_action_receipt
    missing = callback('intent', tool='fixture_read', arguments_sha256='a' * 64)
    callback('error', action_id=missing)
    corrected = callback('intent', tool='fixture_read', arguments_sha256='b' * 64)
    callback('returned-success', action_id=corrected)
    await setup.host.send(bot.id, 'Next normal task')
    setup.fleet[0].finish('Corrected the path and finished')
    await eventually(lambda: setup.host._log[bot.id][turn]['delivery'] == 'completed')
    assert not any(r['t'] == 'recovery' for r in setup.host.messages(bot.id))
    assert setup.host._history(bot.id)[:2] == [
        {'role': 'user', 'content': 'Read the correct file and finish'},
        {'role': 'assistant', 'content': 'Corrected the path and finished'}]
    await eventually(lambda: len(setup.fleet[0].prompts) == 2)
    assert len(setup.fleet) == 1
    setup.fleet[0].finish()
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)


async def test_receipt_persistence_latch_overrides_apparent_model_success(setup):
    bot = setup.store.create('Receipt failure fixture', '', 'claude')
    turn = await setup.host.send(bot.id, 'Preserve journal authority')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    setup.fleet[0]._bot_action_receipt_failed = True
    setup.fleet[0].finish('Backend swallowed the handler admission error')
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
    assert setup.host._log[bot.id][turn]['delivery'] == 'failed'
    assert any(r['t'] == 'recovery' for r in setup.host.messages(bot.id))
    assert setup.host._history(bot.id) == []
    assert not any(n['kind'] == 'finished' for n in setup.host._notices)


async def test_dangling_handler_attempt_cannot_finish_without_review(setup):
    bot = setup.store.create('Unfinished handler fixture', '', 'claude')
    await setup.host.send(bot.id, 'Keep unfinished effect uncertain')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    setup.fleet[0]._bot_action_receipt('intent', tool='fixture_effect', arguments_sha256='a' * 64)
    setup.fleet[0].finish('Incomplete handler evidence')
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
    assert any(r['t'] == 'recovery' for r in setup.host.messages(bot.id))
    assert setup.host._history(bot.id) == []
    assert not any(n['kind'] == 'finished' for n in setup.host._notices)


async def test_successful_action_receipts_have_no_new_128_call_ceiling(setup):
    bot = setup.store.create('Receipt capacity fixture', '', 'claude')
    turn = await setup.host.send(bot.id, 'Record normal authorized actions')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    callback = setup.fleet[0]._bot_action_receipt
    for _ in range(130):
        identifier = callback('intent', tool='fixture_action', arguments_sha256='a' * 64)
        callback('returned-success', action_id=identifier)
    assert len(setup.host._log[bot.id][turn]['action_receipts']) == 130
    setup.fleet[0].finish()
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
    assert not any(r['t'] == 'recovery' for r in setup.host.messages(bot.id))


async def test_other_interrupted_turn_keeps_recovery_continuation_held(setup):
    bot = setup.store.create('Two interruptions fixture', '', 'claude')
    rows = [setup.host._log_new(bot.id, {'t': 'msg', 'who': 'you', 'text': f'Interrupted task {i}',
             'delivery': 'uncertain', 'receipt_version': 1, 'action_receipts': [],
             'conversation': 'dm:' + bot.id}) for i in (1, 2)]
    async def resume(row):
        review = setup.host._recovery_review(bot, row['id'])
        return await action(setup, bot, 'recovery-resume', id=row['id'], expected_revision=review['revision'],
                            owner_note='Inspected existing work; continue remaining task', reconciled_actions={})
    first = await resume(rows[0])
    await eventually(lambda: bool(setup.host._held.get(bot.id)))
    assert all(not e.prompts for e in setup.fleet)
    with pytest.raises(ValueError, match='interrupted'):
        await action(setup, bot, 'queue-send')
    assert [r['id'] for r in setup.host._held[bot.id]] == [first['id']]
    last = await resume(rows[1])
    await eventually(lambda: any(e.prompts for e in setup.fleet))
    active = setup.fleet[-1]
    assert setup.host.procs[bot.id].current['id'] == last['id']
    active.finish()
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
    assert [r['id'] for r in setup.host._held[bot.id]] == [first['id']]
    await action(setup, bot, 'queue-send')
    await eventually(lambda: setup.host.procs[bot.id].turn_active)
    assert setup.host.procs[bot.id].current['id'] == first['id']
    setup.fleet[-1].finish()
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
