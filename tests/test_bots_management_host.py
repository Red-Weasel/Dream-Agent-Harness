"""Owner app revocation remains available when a connection is unavailable."""
import pytest

from dream import config
from dream.bots import apps
from dream.bots.engine import selected_mcp_configs
from test_bots_apps import isolated, mcp  # noqa: F401
from test_bots_apps_host import configured
from test_bots_host import setup, action, eventually  # noqa: F401


async def test_revoke_disabled_app_persists_without_reactivation_and_isolates_peer(setup):
    bot = configured(setup)
    peer = setup.store.create('Other bot', '', 'claude')
    peer.apps = ['example']
    setup.store.save_settings(peer)
    apps.set_server('example', False)
    await setup.host.send(bot.id, 'Owner bot turn')
    await setup.host.send(peer.id, 'Other bot turn')
    await eventually(lambda: len(setup.fleet) == 2 and all(engine.prompts for engine in setup.fleet))
    before = {engine.kwargs['bot'].name: engine for engine in setup.fleet}
    assert not selected_mcp_configs(bot)[0]
    await action(setup, bot, 'app-toggle', id='example')
    assert setup.store.get(bot.id).apps == []
    assert setup.store.get(peer.id).apps == ['example']
    assert before[bot.name].closed and not before[peer.name].closed
    apps.set_server('example', True)
    assert not selected_mcp_configs(setup.store.get(bot.id))[0]
    assert selected_mcp_configs(setup.store.get(peer.id))[0][0]['name'] == 'example'


async def test_disabled_connection_cannot_receive_a_new_bot_grant(setup):
    bot = configured(setup)
    bot.apps = []
    setup.store.save_settings(bot)
    apps.set_server('example', False)
    with pytest.raises(ValueError, match='enable'):
        await action(setup, bot, 'app-toggle', id='example')
    assert setup.store.get(bot.id).apps == []


async def test_owner_can_remove_retained_grant_after_connection_deleted(setup):
    bot = configured(setup)
    config.MCP_CONFIG_PATH.write_text('{"servers": []}')
    await action(setup, bot, 'app-toggle', id='example')
    assert setup.store.get(bot.id).apps == []
    mcp(config.MCP_CONFIG_PATH)
    apps.set_server('example', True)
    assert not selected_mcp_configs(setup.store.get(bot.id))[0]


async def test_missing_connection_cannot_receive_a_new_grant(setup):
    bot = setup.store.create('No app access', '', 'claude')
    with pytest.raises(ValueError):
        await action(setup, bot, 'app-toggle', id='missing')
    assert setup.store.get(bot.id).apps == []
