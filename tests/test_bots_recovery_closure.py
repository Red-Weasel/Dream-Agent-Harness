"""Leaving an impossible continuation unfinished never starts or certifies work."""
import copy

import pytest
from claude_agent_sdk import SdkMcpTool

from dream.bots import host as module
from dream.bots.action_receipts import ReceiptCapacityError, wrap_action_receipt
from dream.bots.host import PersistenceUncertain
from test_bots_host import action, eventually, setup as _setup
from test_bots_reliability import restarted

setup = _setup


def interrupted(setup, bot, **extra):
    return setup.host._log_new(bot.id, {'t': 'msg', 'who': 'you', 'text': 'Interrupted fixture',
        'delivery': 'uncertain', 'conversation': 'dm:' + bot.id, **extra})


def closure(row):
    return {'id': row['id'], 'expected_revision': row['rev'],
            'owner_note': 'Reviewed possible effects. Leave this task unfinished.', 'acknowledge_unfinished': True}


@pytest.mark.parametrize('reason', ['legacy', 'oversized', 'group'])
async def test_impossible_continuation_can_be_left_unfinished_offline(setup, monkeypatch, reason):
    bot = setup.store.create('Unfinished fixture', '', 'claude')
    extra = {'conversation': None} if reason == 'legacy' else {'text': 'x' * module.MESSAGE_MAX} if reason == 'oversized' else {
        'group': 'retired-group', 'conversation': 'group:retired-group:' + bot.id, 'group_context': {}}
    row = interrupted(setup, bot, **extra)
    before = copy.deepcopy(row)
    review = setup.host._recovery_review(bot, row['id'])
    assert review['resume_blocked_reason']
    assert any(r['t'] == 'recovery' for r in setup.host.messages(bot.id))
    async def unavailable(**kwargs):
        raise AssertionError('Closure must not need a provider')
    with monkeypatch.context() as patch:
        patch.setattr(setup.engines, 'refresh', unavailable)
        request = closure(row)
        result = await action(setup, bot, 'recovery-dismiss', **request)
        assert result == {'id': row['id'], 'dismissed': True}
        assert await action(setup, bot, 'recovery-dismiss', **request) == {**result, 'duplicate': True}
        with pytest.raises(ValueError, match='already'):
            await action(setup, bot, 'recovery-dismiss', **{**request, 'owner_note': 'Changed retry'})
    for key in ('text', 'delivery', 'conversation', 'group'):
        assert row.get(key) == before.get(key)
    assert setup.fleet == [] and setup.host.procs == {}
    assert setup.host._history(bot.id) == []
    assert not setup.host._recovery_pending(bot.id)
    with pytest.raises(ValueError, match='does not need'):
        await action(setup, bot, 'recovery-resume', id=row['id'], expected_revision=row['rev'],
                     owner_note='Must not reopen', reconciled_actions={}, acknowledge_legacy=True)
    recovered = restarted(setup)
    try:
        recovered.messages(bot.id)
        assert not recovered._recovery_pending(bot.id)
        assert recovered._history(bot.id) == [] and recovered.procs == {}
    finally:
        await recovered.stop()
    await setup.host.send(bot.id, 'A separate new task')
    await eventually(lambda: setup.fleet and setup.fleet[-1].prompts)
    assert setup.fleet[-1].prompts == ['A separate new task']
    setup.fleet[-1].finish()
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)


@pytest.mark.parametrize('after', [False, True])
async def test_closure_publication_failure_is_not_silent_release(setup, monkeypatch, after):
    bot = setup.store.create('Closure disk fixture', '', 'claude')
    row = interrupted(setup, bot)
    request, before = closure(row), copy.deepcopy(row)
    writer = module.atomic_write
    def fail(path, text):
        if after:
            writer(path, text)
        raise OSError('Fixture closure publication fault')
    with monkeypatch.context() as patch:
        patch.setattr(module, 'atomic_write', fail)
        with pytest.raises(PersistenceUncertain if after else OSError):
            await action(setup, bot, 'recovery-dismiss', **request)
    assert row == before and setup.host._recovery_pending(bot.id)
    assert setup.fleet == [] and setup.host.procs == {}
    recovered = restarted(setup)
    try:
        recovered.messages(bot.id)
        assert recovered._recovery_pending(bot.id) is not after
        if after:
            assert recovered._recovery_dismiss(bot, request)['duplicate']
    finally:
        await recovered.stop()


async def test_near_capacity_closure_uses_bounded_reserve_and_other_debt_stays(setup, monkeypatch):
    bot = setup.store.create('Full fixture', '', 'claude')
    first, second = interrupted(setup, bot), interrupted(setup, bot)
    path = setup.host._log_path(bot.id)
    raw = path.read_bytes()
    monkeypatch.setattr(module, 'LOG_BYTES', len(raw))
    request = closure(first)
    request['owner_note'] = 'Reviewed possible effects. ' * 100
    await action(setup, bot, 'recovery-dismiss', **request)
    assert len(path.read_bytes()) <= len(raw) + module.RECOVERY_RESERVE
    assert setup.host._recovery_pending(bot.id)
    assert setup.fleet == []
    recovered = restarted(setup)
    try:
        recovered.messages(bot.id)
        assert recovered._log[bot.id][first['id']]['recovery']['state'] == 'dismissed'
        assert recovered._recovery_pending(bot.id)
        assert second['id'] in recovered._log[bot.id]
    finally:
        await recovered.stop()


@pytest.mark.parametrize('change', [{'acknowledge_unfinished': False}, {'expected_revision': -1}, {'owner_note': ''}])
async def test_invalid_closure_preserves_original_and_fence(setup, change):
    bot = setup.store.create('Invalid closure fixture', '', 'claude')
    row = interrupted(setup, bot)
    before = copy.deepcopy(row)
    with pytest.raises(ValueError):
        await action(setup, bot, 'recovery-dismiss', **{**closure(row), **change})
    assert row == before and setup.host._recovery_pending(bot.id)
    assert setup.fleet == []


@pytest.mark.parametrize('phase', ['intent', 'terminal'])
async def test_capacity_failure_distinguishes_unentered_and_returned_effects(setup, monkeypatch, phase):
    bot = setup.store.create('Capacity effect fixture', '', 'claude')
    turn = await setup.host.send(bot.id, 'Preserve effect evidence')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    path, effects = setup.host._log_path(bot.id), []
    async def handler(args):
        effects.append('effect')
        monkeypatch.setattr(module, 'LOG_BYTES', len(path.read_bytes()))
        return {}
    wrapped = wrap_action_receipt(setup.fleet[0], SdkMcpTool(name='fixture_effect', description='Private fixture',
        input_schema={'type': 'object'}, handler=handler))
    limit = module.LOG_BYTES
    if phase == 'intent':
        monkeypatch.setattr(module, 'LOG_BYTES', len(path.read_bytes()) - 1)
    with pytest.raises(ReceiptCapacityError, match='history is full'):
        await wrapped.handler({})
    assert effects == ([] if phase == 'intent' else ['effect'])
    receipts = setup.host._log[bot.id][turn]['action_receipts']
    assert receipts == [] if phase == 'intent' else receipts[0]['disposition'] == 'intent'
    monkeypatch.setattr(module, 'LOG_BYTES', limit)
    setup.fleet[0].finish('Swallowed receipt failure')
    await eventually(lambda: not setup.host.procs[bot.id].turn_active)
    assert setup.host._recovery_pending(bot.id)
    assert setup.host._log[bot.id][turn]['delivery'] == 'failed'
