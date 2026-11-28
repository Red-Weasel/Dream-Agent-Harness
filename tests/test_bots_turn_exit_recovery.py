"""A worker exit cannot promote unfinished output to completed conversation state."""
import asyncio

import pytest

from dream.bots import host as module
from test_bots_host import eventually, setup as _setup
from test_bots_reliability import restarted

setup = _setup


@pytest.mark.parametrize('boundary', ['turn_start', 'turn_end', 'routine', 'outside', 'finish_cancel', 'disk'])
async def test_bookkeeping_failure_requires_review_without_host_restart(setup, monkeypatch, boundary):
    bot = setup.store.create('Interrupted fixture', '', 'claude')
    if boundary == 'turn_start':
        original_event = setup.host.on_event
        def event(bot_id, kind, data):
            if kind == 'turn_start':
                raise OSError('fixture start publication failure')
            return original_event(bot_id, kind, data)
        monkeypatch.setattr(setup.host, 'on_event', event)
    turn = await setup.host.send(bot.id, 'Preserve original work')
    if boundary != 'turn_start':
        await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
        proc = setup.host.procs[bot.id]
        callback = proc.instance._bot_action_receipt
        aid = callback('intent', tool='fixture_write', arguments_sha256='a' * 64)
        callback('returned-success', action_id=aid)
        original_event = setup.host.on_event
        def event(bot_id, kind, data):
            if kind == 'turn_end' and boundary in {'turn_end', 'disk'}:
                raise OSError('fixture end publication failure')
            return original_event(bot_id, kind, data)
        monkeypatch.setattr(setup.host, 'on_event', event)
        if boundary == 'routine':
            proc.current['routine'] = 'fixture-routine'
            def fail(*args, **kwargs):
                raise OSError('fixture routine publication failure')
            monkeypatch.setattr(module.Routines, 'add_run', fail)
        if boundary == 'outside':
            original_outside = setup.host._outside
            def outside(value):
                if setup.host.procs[value.id].turn_active:
                    raise OSError('fixture outside inspection failure')
                return original_outside(value)
            monkeypatch.setattr(setup.host, '_outside', outside)
        if boundary == 'finish_cancel':
            original_usage = setup.host._usage_record
            async def usage(proc, operation, *args):
                if operation == 'finish':
                    raise asyncio.CancelledError()
                return await original_usage(proc, operation, *args)
            monkeypatch.setattr(setup.host, '_usage_record', usage)
        if boundary == 'disk':
            def fail_write(*args, **kwargs):
                raise OSError('fixture disk unavailable')
            monkeypatch.setattr(module, 'atomic_write', fail_write)
        setup.fleet[0].finish('Partial output must remain reviewable')
    await eventually(lambda: not setup.host.procs[bot.id].turn_active
                     and setup.host._log[bot.id][turn].get('delivery') == 'uncertain')
    assert setup.host._status(bot.id) == 'needs'
    review = setup.host._recovery_review(bot, turn)
    assert review['original_request'] == 'Preserve original work'
    if boundary != 'turn_start':
        assert review['actions'][0]['disposition'] == 'returned-success'
    with pytest.raises(ValueError, match='interrupted'):
        await setup.host.send(bot.id, 'Do not bypass review')
    assert setup.host._history(bot.id) == []


async def test_legacy_reply_stays_display_only_after_parent_pruning_and_reload(setup):
    bot = setup.store.create('Legacy fixture', '', 'claude')
    completed = setup.host._log_new(bot.id, {'t': 'msg', 'who': 'you', 'text': 'Completed earlier task',
        'delivery': 'completed', 'conversation': 'dm:' + bot.id})
    failed = setup.host._log_new(bot.id, {'t': 'msg', 'who': 'you', 'text': 'Failed old task',
        'delivery': 'failed', 'conversation': 'dm:' + bot.id})
    reply = setup.host._log_new(bot.id, {'t': 'msg', 'who': 'bot', 'text': 'Ambiguous old output',
        'conversation': 'dm:' + bot.id})
    # Earlier retention could already have removed the parent. Do not guess its
    # ownership from an unrelated surviving task, even when no streaming flag exists.
    del setup.host._log[bot.id][failed['id']]
    setup.host._write_log(bot.id, reply)
    recovered = restarted(setup)
    try:
        assert 'Ambiguous old output' in str(recovered.messages(bot.id))
        assert recovered._history(bot.id) == [{'role': 'user', 'content': completed['text']}]
    finally:
        await recovered.stop()
