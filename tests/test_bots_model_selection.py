"""Catalog races must not silently replace a bot's saved model with its default."""
from unittest.mock import AsyncMock

import pytest

from test_bots_host import setup, action


@pytest.mark.parametrize('requested', ['removed-model', False, {}, []])
async def test_missing_catalog_choice_keeps_model_and_does_not_stop_bot(setup, monkeypatch, requested):
    bot = setup.store.create('Catalog race fixture', '', 'claude')
    bot.model, bot.effort = 'saved-custom-model', 'high'
    setup.store.save_settings(bot)
    before = (bot.home() / 'settings.json').read_bytes()
    stop = AsyncMock()
    monkeypatch.setattr(setup.host, 'stop_process', stop)
    reason = 'no longer in the engine.*catalog' if isinstance(requested, str) else 'id must be text'
    with pytest.raises(ValueError, match=reason):
        await action(setup, bot, 'bot-model', id=requested)
    assert (bot.home() / 'settings.json').read_bytes() == before
    assert setup.store.get(bot.id).model == 'saved-custom-model'
    stop.assert_not_awaited()


@pytest.mark.parametrize('requested', ['', None, 'claude-sonnet-5-5'])
async def test_explicit_reset_or_known_choice_replaces_retained_model(setup, requested):
    bot = setup.store.create('Configured model fixture', '', 'claude')
    bot.model = 'saved-custom-model'
    setup.store.save_settings(bot)
    await action(setup, bot, 'bot-model', id=requested)
    assert setup.store.get(bot.id).model == (requested or None)
