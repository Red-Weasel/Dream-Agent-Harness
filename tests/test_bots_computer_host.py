"""Computer leases apply before accepted work and atomic group deliveries."""
import pytest

from test_bots_computers import Runtime
from test_bots_host import setup, eventually


async def test_human_control_refuses_group_before_any_member_or_transcript_changes(setup):
    setup.host.computers.runtime = Runtime()
    first = setup.store.create('First', '', 'claude')
    second = setup.store.create('Second', '', 'claude')
    group = setup.host.create_group('Pair', [first.id, second.id])
    await setup.host.computers.action(second.id, {'op': 'session', 'control': True})
    with pytest.raises(ValueError, match='Release control'):
        await setup.host.send_group(group, 'Do shared work')
    assert not setup.host._groups[group]['messages']
    assert not setup.fleet
    assert not any(row.get('queued') for row in setup.host._log.get(first.id, {}).values())


async def test_active_turn_refuses_takeover_then_human_lease_refuses_new_work(setup):
    setup.host.computers.runtime = Runtime()
    bot = setup.store.create('Worker', '', 'claude')
    await setup.host.send(bot.id, 'Start work')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    with pytest.raises(ValueError, match='Stop the bot'):
        await setup.host.computers.action(bot.id, {'op': 'session', 'control': True})
    await setup.host.stop_turn(bot.id)
    await setup.host.computers.action(bot.id, {'op': 'session', 'control': True})
    with pytest.raises(ValueError, match='Release control'):
        await setup.host.send(bot.id, 'More work')
    assert setup.fleet[0].prompts == ['Start work']


async def test_delete_stops_only_registered_computer_and_retains_home(setup):
    class Tracked(Runtime):
        def __init__(self):
            super().__init__()
            self.stopped = []

        def registered(self, bot):
            return True

        async def stop(self, bot):
            self.stopped.append(bot)

    runtime = Tracked()
    setup.host.computers.runtime = runtime
    bot = setup.store.create('Disposable', '', 'claude')
    await setup.host.act({'type': 'delete', 'sel': {'kind': 'bot', 'id': bot.id}, 'p': {}})
    assert runtime.stopped == [bot.id]
    assert not setup.host.computers._human and not setup.host.computers._locks
    assert bot.id not in [row.id for row in setup.store.list()]
