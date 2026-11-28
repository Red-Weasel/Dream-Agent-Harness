"""Controlled interrupted BotHost prefixes, never owner state or providers."""
import copy

import pytest

from test_bots_host import eventually, setup as _setup
from test_bots_reliability import restarted

setup = _setup


async def crash(setup, bot):
    raw = setup.host._log_path(bot.id).read_bytes()
    await setup.host.stop()
    setup.host._log_path(bot.id).write_bytes(raw)
    return restarted(setup)


async def test_interrupted_partial_visible_but_not_completed_model_history(setup):
    bot = setup.store.create('Recovery fixture', '', 'claude')
    await setup.host.send(bot.id, 'Original task')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    setup.host.on_event(bot.id, 'text_delta', 'Unfinished claim')
    recovered = await crash(setup, bot)
    try:
        assert 'Unfinished claim' in str(recovered.messages(bot.id))
        assert recovered._history(bot.id) == []
        assert recovered._status(bot.id) == 'needs'
        assert recovered.procs == {}
    finally:
        await recovered.stop()


async def test_review_and_resume_preserve_original_request_without_replay(setup):
    bot = setup.store.create('Recovery fixture', '', 'claude')
    turn = await setup.host.send(bot.id, 'Original task')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    callback = setup.host.procs[bot.id].instance._bot_action_receipt
    aid = callback('intent', tool='fixture_write', arguments_sha256='a' * 64)
    recovered = await crash(setup, bot)
    try:
        sel = {'kind': 'bot', 'id': bot.id}
        review = await recovered.act({'type': 'recovery-review', 'sel': sel, 'p': {'id': turn}})
        assert review['original_request'] == 'Original task'
        assert review['unresolved_actions'] == [aid]
        request = {'type': 'recovery-resume', 'sel': sel, 'p': {
            'id': turn, 'expected_revision': review['revision'], 'owner_note': 'Inspected the fixture file. Continue remaining work.',
            'reconciled_actions': {aid: 'The write happened. Do not repeat it.'}}}
        result = await recovered.act(copy.deepcopy(request))
        again = await recovered.act(copy.deepcopy(request))
        assert result['id'] == again['id']
        await eventually(lambda: len(setup.fleet) == 2 and setup.fleet[-1].prompts)
        text = setup.fleet[-1].prompts[0]
        assert 'Original task' in text and 'Do not repeat it.' in text
        assert 'not independently verified' in text
        assert len(setup.fleet[-1].prompts) == 1
        assert recovered._log[bot.id][turn]['delivery'] == 'uncertain'
        setup.fleet[-1].finish()
        await eventually(lambda: not recovered.procs[bot.id].turn_active)
    finally:
        await recovered.stop()


async def test_resume_requires_reports_and_current_revision(setup):
    bot = setup.store.create('Recovery fixture', '', 'claude')
    turn = await setup.host.send(bot.id, 'Original task')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    aid = setup.host.procs[bot.id].instance._bot_action_receipt('intent', tool='fixture_write', arguments_sha256='a' * 64)
    recovered = await crash(setup, bot)
    try:
        sel = {'kind': 'bot', 'id': bot.id}
        review = await recovered.act({'type': 'recovery-review', 'sel': sel, 'p': {'id': turn}})
        base = {'id': turn, 'expected_revision': review['revision'], 'owner_note': 'Review first', 'reconciled_actions': {}}
        with pytest.raises(ValueError, match='action'):
            await recovered.act({'type': 'recovery-resume', 'sel': sel, 'p': base})
        with pytest.raises(ValueError, match='changed'):
            await recovered.act({'type': 'recovery-resume', 'sel': sel, 'p': {**base, 'expected_revision': review['revision'] - 1,
                'reconciled_actions': {aid: 'Inspected effect'}}})
        assert recovered.procs == {}
        assert len(setup.fleet) == 1
    finally:
        await recovered.stop()


async def test_completed_turn_history_remains_and_no_recovery_card(setup):
    bot = setup.store.create('Recovery fixture', '', 'claude')
    await setup.host.send(bot.id, 'Completed task')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    setup.fleet[0].finish('Verified fixture answer')
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
    recovered = await crash(setup, bot)
    try:
        assert recovered._history(bot.id) == [{'role': 'user', 'content': 'Completed task'},
                                             {'role': 'assistant', 'content': 'Verified fixture answer'}]
        assert not any(r['t'] == 'recovery' for r in recovered.messages(bot.id))
    finally:
        await recovered.stop()


def test_orphaned_linked_partial_never_becomes_completed_history():
    from dream.bots.recovery import completed_history
    assert completed_history({'e2': {'id': 'e2', 't': 'msg', 'who': 'bot', 'text': 'Unfinished',
                                    'turn_id': 'e1', 'conversation': 'dm:fixture'}}, 'dm:fixture') == []


async def test_group_send_recovery_preflight_has_no_partial_dispatch(setup):
    a, b = [setup.store.create(name, '', 'claude') for name in ('First', 'Second')]
    group = setup.host.create_group('Team', [a.id, b.id])
    setup.host._log_new(b.id, {'t': 'msg', 'who': 'you', 'text': 'Interrupted', 'delivery': 'uncertain',
                               'conversation': 'dm:' + b.id})
    with pytest.raises(ValueError, match='interrupted'):
        await setup.host.send_group(group, 'Must not reach any member')
    assert not setup.host._groups[group]['messages']
    assert setup.fleet == []
    assert all(not p.queue for p in setup.host.procs.values())


async def test_group_change_during_refresh_refuses_resume(setup, monkeypatch):
    a, b = [setup.store.create(name, '', 'claude') for name in ('First', 'Second')]
    group = setup.host.create_group('Team', [a.id, b.id])
    result = await setup.host.send_group(group, 'Original group request')
    await eventually(lambda: len(setup.fleet) == 2 and all(e.prompts for e in setup.fleet))
    recovered = await crash(setup, a)
    try:
        turn = result['messages'][0]
        review = recovered._recovery_review(a, turn)
        async def changed(**kwargs):
            recovered._groups[group]['revision'] += 1
        monkeypatch.setattr(recovered.engines, 'refresh', changed)
        with pytest.raises(ValueError, match='group changed'):
            await recovered.act({'type': 'recovery-resume', 'sel': {'kind': 'bot', 'id': a.id}, 'p': {
                'id': turn, 'expected_revision': review['revision'], 'owner_note': 'Reviewed this member',
                'reconciled_actions': {}}})
        assert recovered.procs == {}
    finally:
        await recovered.stop()


async def test_legacy_stopped_turn_requires_explicit_effect_review(setup):
    bot = setup.store.create('Legacy fixture', '', 'claude')
    row = setup.host._log_new(bot.id, {'t': 'msg', 'who': 'you', 'text': 'Old stopped task',
        'delivery': 'stopped', 'delivered': True, 'conversation': 'dm:' + bot.id})
    assert setup.host._status(bot.id) == 'needs'
    review = setup.host._recovery_review(bot, row['id'])
    assert review['legacy']
    with pytest.raises(ValueError, match='older turn'):
        await setup.host.act({'type': 'recovery-resume', 'sel': {'kind': 'bot', 'id': bot.id},
            'p': {'id': row['id'], 'expected_revision': review['revision'], 'owner_note': 'Review remaining task',
                  'reconciled_actions': {}}})
    assert setup.fleet == []
