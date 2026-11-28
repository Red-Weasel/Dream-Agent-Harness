"""Bots' shared HTTP errors identify Antigravity, not the separate legacy CLI."""
import json
import httpx

from dream.bots.store import BotStore
from dream.core.engine import Engine
from dream.core.backends import direct
from dream.core.backends.transports import base
from dream.core.backends.transports.antigravity import AntigravityTransport
from dream.core.providers import PROVIDERS
from dream.core.signin.store import Credential
from test_bots_engine_isolation import bot_mode


async def test_actual_bot_http_denial_names_antigravity(tmp_path, monkeypatch):
    calls = []
    class Saved:
        async def current(self):
            return Credential('gemini', 'synthetic', 'synthetic', 9999999999)

    def denied(request):
        calls.append(request)
        return httpx.Response(403, json={'error': {'code': 403, 'message': 'Synthetic license denial (#3501)'}})

    monkeypatch.setattr(direct, 'credentials_for', lambda provider: Saved())
    monkeypatch.setattr(base, 'TRANSPORT', httpx.MockTransport(denied))
    record = BotStore(tmp_path / 'bots').create('Synthetic', '', 'gemini')
    engine = Engine(provider='gemini', model='gemini-3.8-flash', bot=bot_mode(record), workspace=record.work())
    try:
        await engine.start()
        assert isinstance(engine.backend._transport, AntigravityTransport)
        events = [event async for event in engine.ask('Synthetic greeting')]
        failures = [event.data for event in events if event.kind == 'error']
        assert failures and 'Gemini · Antigravity' in str(failures)
        assert 'enterprise/API legacy' not in str(failures)
        assert len(calls) == 1
        assert calls[0].url.host == 'daily-cloudcode-pa.googleapis.com'
        assert json.loads(calls[0].content)['model'] == 'gemini-3.8-flash'
        assert PROVIDERS['gemini'].label == 'Gemini CLI · enterprise/API legacy'
    finally:
        await engine.stop(consolidate=False)
