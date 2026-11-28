"""The Settings model menu can clear the saved engine override."""
import pytest

from dream.bots import settings
from dream.core.copilot_catalog import CatalogUnavailable, catalog
from test_bots_host import action, setup


async def test_provider_default_clears_model_and_thinking(setup):
    await action(setup, None, 'default-model', engine='claude', model='claude-sonnet-4-6')
    await action(setup, None, 'default-effort', engine='claude', effort='high')
    before = settings.read()['engines']['claude']
    with pytest.raises(ValueError, match="from the engine's list"):
        await action(setup, None, 'default-model', engine='claude', model='outside-the-catalog')
    assert settings.read()['engines']['claude'] == before

    await action(setup, None, 'default-model', engine='claude', model='')
    assert settings.read()['engines']['claude'] == {**before, 'model': None, 'effort': None}


async def test_copilot_can_clear_default_with_saved_limits_and_expired_catalog(setup, monkeypatch):
    monkeypatch.setattr(catalog, 'card', lambda _: {'context_window': 65536, 'max_output': 4096})
    settings.save({'engines': {'copilot': {
        'model': 'fixture-model', 'context_window': 32768, 'max_output_tokens': 2048,
    }}})

    def expired(_):
        raise CatalogUnavailable('Refresh models.')

    monkeypatch.setattr(catalog, 'card', expired)
    await action(setup, None, 'default-model', engine='copilot', model='')
    assert settings.read()['engines']['copilot'] == {
        'model': None, 'effort': None, 'context_window': 32768, 'max_output_tokens': 2048,
    }
