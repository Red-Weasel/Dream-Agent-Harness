"""Owner mode changes apply after authorization at the actual handler boundary."""
from contextlib import asynccontextmanager

import httpx
import pytest

from dream.core.engine import Engine
from dream.core.backends.transports.base import Transport
from test_session_agents import setup as setup
from test_session_agents import eventually, start_payload
from test_compaction import _FakeResponse, _text_round, _tool_round


@pytest.mark.usefixtures('setup')
async def test_owner_downgrade_after_authorization_cannot_write(request):
    state = request.getfixturevalue('setup')
    engines, allowed = [], []
    class Scripted(Transport):
        api = 'permission-boundary-fixture'
        timeout = httpx.Timeout(5)
        def __init__(self):
            self.calls = 0
        @asynccontextmanager
        async def stream(self, payload):
            self.calls += 1
            assert self.calls <= 2
            lines = (_tool_round('write_file', '{"path":"must-not-write.txt","content":"forbidden"}')
                     if self.calls == 1 else _text_round('Write result observed.'))
            yield _FakeResponse(lines)
    def factory(**kwargs):
        engine = Engine(**kwargs)
        transport = Scripted()
        engine._bot_transport = lambda: transport
        # The authorization itself, not the owner's prompt: in Auto a workspace write is authorized without asking
        # (DREAM-481), and it is what happens AFTER that authorization this test is about.
        original = engine._tool_verdict
        async def verdict(name, arguments):
            result = await original(name, arguments)
            if name == 'write_file':
                allowed.append(result[0])
                state.mode = 'plan'
            return result
        engine._tool_verdict = verdict
        engines.append(engine)
        return engine
    state.host.engine_factory = factory
    await state.host.control(start_payload(provider='codex', model='gpt-6.1-sol'))
    await eventually(lambda: any(event.data.get('state') == 'completed' for event in state.events))
    assert allowed == [True]
    assert not (state.workspace / 'must-not-write.txt').exists()
    outcomes = [str(message.get('content')) for message in engines[0].backend.messages if message.get('role')=='tool']
    assert any('plan mode' in text for text in outcomes), outcomes
    assert all('NameError' not in text and 'AttributeError' not in text for text in outcomes)
    host = next(iter(state.host._scopes.values()))
    frames = host.messages(state.host._rows['a' * 32]['_bot_id'])
    assert any(frame.get('t') == 'tool' for frame in frames)
