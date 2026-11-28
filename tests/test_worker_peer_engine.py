"""Only ordinary Dream sessions opt their managed workers into peer messaging."""
from types import SimpleNamespace

import pytest

from dream.bots.mode import BotMode
from dream.core import engine as module


@pytest.mark.parametrize('is_bot', [False, True])
async def test_engine_explicitly_scopes_peer_messaging(tmp_path, monkeypatch, is_bot):
    bot = BotMode(tmp_path / 'bot', tmp_path, 'Fixture', False, ()) if is_bot else None
    engine = module.Engine(provider='openai', model='fixture', workspace=tmp_path, bot=bot)
    engine._built_tools = {'tools': []}
    monkeypatch.setattr(engine, '_system_prompt', lambda: 'Fixture system')
    monkeypatch.setattr(engine, '_bot_transport', lambda: None)
    captured = {}

    def backend(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(set_effort=lambda _: None)

    monkeypatch.setattr(module, 'OpenAICompatBackend', backend)
    await engine._create_backend()
    assert captured['worker_messaging'] is (not is_bot)
    if is_bot:
        assert captured['subagents'] == {}
