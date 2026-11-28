"""Explicit per-bot app access uses current connection identity and safe retries."""
import asyncio
import json

import pytest

from dream import config
from dream.bots import apps
from test_bots_apps import isolated, mcp, plugin  # noqa: F401
from test_bots_apps_host import configured
from test_bots_host import setup, action, eventually  # noqa: F401


def revision(identifier='example'):
    return next(row['revision'] for row in apps.listing()['servers'] if row['id'] == identifier)


def unselected(setup):
    bot = configured(setup)
    bot.apps = []
    setup.store.save_settings(bot)
    return bot


def identity(setup, bot):
    return next(row['app_access_identity'] for row in setup.host.snapshot()['bots'] if row['id'] == bot.id)


async def set_access(setup, bot, value, **overrides):
    payload = {'id': 'example', 'value': value, 'expected_revision': revision(),
               'expected_bot_identity': identity(setup, bot)}
    payload.update(overrides)
    return await action(setup, bot, 'app-set', **payload)


async def test_explicit_set_retry_does_not_toggle_or_close_running_engine(setup):
    bot = unselected(setup)
    result = await set_access(setup, bot, True)
    assert result == {'id': 'example', 'bot_id': bot.id, 'value': True, 'changed': True}
    assert setup.store.get(bot.id).apps == ['example']
    await setup.host.send(bot.id, 'First turn')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    result = await set_access(setup, bot, True)
    assert result['changed'] is False and result['value'] is True
    assert not setup.fleet[0].closed and not setup.fleet[0].cancelled
    assert setup.store.get(bot.id).apps == ['example']


async def test_revoke_closes_only_selected_engine_and_retry_is_noop(setup):
    bot = configured(setup)
    peer = setup.store.create('Other bot', '', 'claude')
    peer.apps = ['example']
    setup.store.save_settings(peer)
    for record in (bot, peer):
        await setup.host.send(record.id, 'Work')
    await eventually(lambda: len(setup.fleet) == 2 and all(engine.prompts for engine in setup.fleet))
    engines = {engine.kwargs['bot'].name: engine for engine in setup.fleet}
    result = await set_access(setup, bot, False)
    assert result['changed'] is True and result['value'] is False
    assert setup.store.get(bot.id).apps == []
    assert setup.store.get(peer.id).apps == ['example']
    assert engines[bot.name].closed and not engines[peer.name].closed
    await setup.host.send(bot.id, 'Work without app')
    await eventually(lambda: len(setup.fleet) == 3 and setup.fleet[-1].prompts)
    result = await set_access(setup, bot, False)
    assert result['changed'] is False
    assert not setup.fleet[-1].closed
    future = setup.store.create('Future bot', '', 'claude')
    assert future.apps == []


@pytest.mark.parametrize('value', [None, 'true', 'false', 0, 1, [], {}])
async def test_nonboolean_rejected_without_changing_access(setup, value):
    bot = unselected(setup)
    with pytest.raises(ValueError):
        await set_access(setup, bot, value)
    assert setup.store.get(bot.id).apps == []


@pytest.mark.parametrize('patch', [
    {'expected_revision': None}, {'expected_revision': ''}, {'expected_revision': 1},
    {'extra': True}, {'id': ''}, {'id': '../bad'},
    {'expected_bot_identity': None}, {'expected_bot_identity': ''}, {'expected_bot_identity': 1},
])
async def test_malformed_fields_rejected_even_for_noop(setup, patch):
    bot = unselected(setup)
    with pytest.raises(ValueError):
        await set_access(setup, bot, False, **patch)
    assert setup.store.get(bot.id).apps == []


@pytest.mark.parametrize('change', ['disabled', 'deleted', 'replaced'])
async def test_new_grant_rejects_unavailable_or_replaced_connection(setup, change):
    bot = unselected(setup)
    before = revision()
    captured_identity = identity(setup, bot)
    if change == 'disabled':
        apps.set_server('example', False)
    elif change == 'deleted':
        config.MCP_CONFIG_PATH.write_text('{"servers": []}')
    else:
        data = json.loads(config.MCP_CONFIG_PATH.read_text())
        data['servers'][0]['args'] = ['replacement']
        config.MCP_CONFIG_PATH.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        await action(setup, bot, 'app-set', id='example', value=True, expected_revision=before,
                     expected_bot_identity=captured_identity)
    assert setup.store.get(bot.id).apps == []


@pytest.mark.parametrize('change', ['disabled', 'deleted', 'replaced'])
async def test_retained_grant_can_be_explicitly_revoked_after_change(setup, change):
    bot = configured(setup)
    before = revision()
    captured_identity = identity(setup, bot)
    if change == 'disabled':
        apps.set_server('example', False)
    elif change == 'deleted':
        config.MCP_CONFIG_PATH.unlink()
    else:
        mcp(config.MCP_CONFIG_PATH)
    result = await action(setup, bot, 'app-set', id='example', value=False, expected_revision=before,
                          expected_bot_identity=captured_identity)
    assert result['changed'] is True
    assert setup.store.get(bot.id).apps == []
    result = await action(setup, bot, 'app-set', id='example', value=False, expected_revision=before,
                          expected_bot_identity=captured_identity)
    assert result['changed'] is False


@pytest.mark.parametrize('change', ['disabled', 'deleted', 'replaced', 'bot-removed'])
async def test_grant_rechecks_after_engine_stop_before_write(setup, monkeypatch, change):
    bot = unselected(setup)
    before = revision()
    captured_identity = identity(setup, bot)
    stop = setup.host.stop_process
    async def stop_then_change(bot_id):
        await stop(bot_id)
        if change == 'disabled':
            apps.set_server('example', False)
        elif change == 'deleted':
            config.MCP_CONFIG_PATH.write_text('{"servers": []}')
        elif change == 'replaced':
            mcp(config.MCP_CONFIG_PATH)
        else:
            setup.store.delete(bot_id)
    monkeypatch.setattr(setup.host, 'stop_process', stop_then_change)
    with pytest.raises(ValueError):
        await action(setup, bot, 'app-set', id='example', value=True, expected_revision=before,
                     expected_bot_identity=captured_identity)
    monkeypatch.setattr(setup.host, 'stop_process', stop)
    if change == 'bot-removed':
        with pytest.raises(KeyError):
            setup.store.get(bot.id)
    else:
        assert setup.store.get(bot.id).apps == []


async def test_disabled_plugin_parent_prevents_grant(setup):
    bot = unselected(setup)
    plugin()
    with pytest.raises(ValueError, match='enable'):
        await set_access(setup, bot, True, id='plugin-server', expected_revision=revision('plugin-server'))
    assert setup.store.get(bot.id).apps == []


async def test_removed_bot_and_group_are_not_grant_targets(setup):
    bot = unselected(setup)
    peer = setup.store.create('Peer', '', 'claude')
    group = setup.host.create_group('Team', [bot.id, peer.id])
    p = {'id': 'example', 'value': True, 'expected_revision': revision(),
         'expected_bot_identity': identity(setup, bot)}
    with pytest.raises(ValueError, match='bot'):
        await setup.host.act({'type': 'app-set', 'sel': {'kind': 'group', 'id': group}, 'p': p})
    setup.store.delete(bot.id)
    with pytest.raises(ValueError, match='no longer exists'):
        await action(setup, bot, 'app-set', **p)
    assert setup.store.get(peer.id).apps == []


async def test_concurrent_identical_requests_commit_once(setup):
    bot = unselected(setup)
    results = await asyncio.gather(set_access(setup, bot, True), set_access(setup, bot, True))
    assert sorted(result['changed'] for result in results) == [False, True]
    assert setup.store.get(bot.id).apps == ['example']


async def test_grant_closes_selected_engine_and_preserves_latest_other_settings(setup, monkeypatch):
    bot = unselected(setup)
    await setup.host.send(bot.id, 'Work')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    stop = setup.host.stop_process
    async def stop_then_update(bot_id):
        await stop(bot_id)
        latest = setup.store.get(bot_id)
        latest.label = 'Updated while stopping'
        setup.store.save_settings(latest)
    monkeypatch.setattr(setup.host, 'stop_process', stop_then_update)
    await set_access(setup, bot, True)
    monkeypatch.setattr(setup.host, 'stop_process', stop)
    assert setup.fleet[0].closed
    assert setup.store.get(bot.id).label == 'Updated while stopping'
    assert setup.store.get(bot.id).apps == ['example']


async def test_stop_failure_does_not_publish_a_grant(setup, monkeypatch):
    bot = unselected(setup)
    stop = setup.host.stop_process
    async def fail(bot_id):
        raise RuntimeError('Could not stop engine')
    monkeypatch.setattr(setup.host, 'stop_process', fail)
    with pytest.raises(RuntimeError, match='stop engine'):
        await set_access(setup, bot, True)
    monkeypatch.setattr(setup.host, 'stop_process', stop)
    assert setup.store.get(bot.id).apps == []


@pytest.mark.parametrize('desired', [False, True])
async def test_response_failure_after_commit_can_be_retried_without_reversing_access(setup, monkeypatch, desired):
    bot = unselected(setup) if desired else configured(setup)
    save = setup.store.save_settings
    def commit_then_fail(record):
        save(record)
        raise OSError('Simulated durability failure after replace')
    monkeypatch.setattr(setup.store, 'save_settings', commit_then_fail)
    with pytest.raises((OSError, ValueError)):
        await set_access(setup, bot, desired)
    monkeypatch.setattr(setup.store, 'save_settings', save)
    result = await set_access(setup, bot, desired)
    assert result['changed'] is False
    assert ('example' in setup.store.get(bot.id).apps) is desired


async def test_cancellation_while_engine_stops_does_not_publish(setup, monkeypatch):
    bot = unselected(setup)
    stop = setup.host.stop_process
    entered = asyncio.Event()
    async def wait(bot_id):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(setup.host, 'stop_process', wait)
    task = asyncio.create_task(set_access(setup, bot, True))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.setattr(setup.host, 'stop_process', stop)
    assert setup.store.get(bot.id).apps == []


@pytest.mark.parametrize('desired', [False, True])
async def test_same_slug_same_second_replacement_rejects_captured_identity(setup, desired):
    bot = unselected(setup)
    captured = identity(setup, bot)
    await action(setup, bot, 'delete')
    replacement = setup.store.create(bot.name, '', 'claude')
    assert replacement.id == bot.id
    replacement.created = bot.created  # Force the timestamp collision even at a second boundary.
    setup.store.save_settings(replacement)
    assert identity(setup, replacement) != captured
    with pytest.raises(ValueError, match='Reopen app access'):
        await set_access(setup, replacement, desired, expected_bot_identity=captured)
    assert setup.store.get(replacement.id).apps == []


async def test_replacement_during_engine_stop_refuses_grant(setup, monkeypatch):
    bot = unselected(setup)
    captured = identity(setup, bot)
    stop = setup.host.stop_process
    async def replace_after_stop(bot_id):
        await stop(bot_id)
        setup.store.delete(bot_id)
        replacement = setup.store.create(bot.name, '', 'claude')
        replacement.created = bot.created
        setup.store.save_settings(replacement)
    monkeypatch.setattr(setup.host, 'stop_process', replace_after_stop)
    with pytest.raises(ValueError, match='Reopen app access'):
        await set_access(setup, bot, True, expected_bot_identity=captured)
    monkeypatch.setattr(setup.host, 'stop_process', stop)
    assert setup.store.get(bot.id).apps == []


async def test_new_host_rejects_previous_host_identity(setup):
    from dream.bots.host import BotHost
    from dream.bots.server import BotsServer
    bot = unselected(setup)
    captured = identity(setup, bot)
    fresh = BotHost(setup.store, BotsServer(state_provider=lambda: {}), engines=setup.engines,
                    apps=lambda: {'servers': [], 'plugins': [], 'skills': 0})
    try:
        current = next(row['app_access_identity'] for row in fresh.snapshot()['bots'] if row['id'] == bot.id)
        assert current != captured
        with pytest.raises(ValueError, match='Reopen app access'):
            await fresh.act({'type': 'app-set', 'sel': {'kind': 'bot', 'id': bot.id}, 'p': {
                'id': 'example', 'value': True, 'expected_revision': revision(),
                'expected_bot_identity': captured}})
    finally:
        await fresh.stop()
    assert setup.store.get(bot.id).apps == []


async def test_identity_stays_stable_through_save_retry_and_revoke(setup):
    bot = unselected(setup)
    captured = identity(setup, bot)
    for desired in (True, True, False, False):
        await set_access(setup, bot, desired, expected_bot_identity=captured)
        assert identity(setup, bot) == captured


async def test_missing_bot_identity_cannot_use_a_freshly_minted_token(setup):
    bot = unselected(setup)
    identity(setup, bot)
    with pytest.raises(ValueError, match='checklist'):
        await action(setup, bot, 'app-set', id='example', value=True, expected_revision=revision())
    assert setup.store.get(bot.id).apps == []
