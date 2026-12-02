"""A Bot on Gemini is refused in words that name Antigravity, not the separate legacy CLI (DREAM-833).

Before DREAM-833 this file checked the label on a 403 from Dream's own request to Google
(test_actual_bot_http_denial_names_antigravity). Gemini is no longer sent by Dream itself; it runs through Google's
own program, which uses its own tools, so a Bot (whose tools Dream runs) is refused before anything is sent."""
import httpx
import pytest

from dream.bots.store import BotStore
from dream.core.engine import Engine
from dream.core.backends import direct
from dream.core.backends.transports import antigravity_cli, base
from dream.core.providers import PROVIDERS
from test_bots_engine_isolation import bot_mode


async def test_actual_bot_on_gemini_is_refused_naming_antigravity_and_sends_google_nothing(tmp_path, monkeypatch):
    calls = []

    def answered(request):
        calls.append(request)
        return httpx.Response(403, json={'error': {'code': 403, 'message': 'Synthetic license denial (#3501)'}})

    monkeypatch.setattr(direct, 'credentials_for', lambda provider: pytest.fail(f'a sign-in was read for {provider}'))
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(answered))
    # The program counts as installed so the Bot starts; it is never started: the refusal comes first.
    monkeypatch.setattr(antigravity_cli, 'installed', lambda: '/synthetic/agy')
    record = BotStore(tmp_path / 'bots').create('Synthetic', '', 'gemini')
    engine = Engine(provider='gemini', model='gemini-3.8-flash', bot=bot_mode(record), workspace=record.work())
    try:
        await engine.start()
        assert isinstance(engine.backend._transport, antigravity_cli.AntigravityCliTransport)
        assert engine.backend._transport.model == 'gemini-3.8-flash'
        assert engine.provider.label == 'Gemini · Antigravity'
        events = [event async for event in engine.ask('Synthetic greeting')]
        said = ' '.join(str(event.data) for event in events if event.kind in ('error', 'system', 'result'))
        assert "Google's Antigravity program" in said and 'Choose another model' in said
        assert 'enterprise/API legacy' not in said
        assert next(event for event in events if event.kind == 'result').data['is_error'] is True
        assert calls == []                                 # Dream sent Google nothing
        assert PROVIDERS['gemini'].label == 'Gemini CLI · enterprise/API legacy'
    finally:
        await engine.stop(consolidate=False)
