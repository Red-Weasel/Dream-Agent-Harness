"""DREAM-437: a helper started from a conversation (Workspace tools → Dream Agents) said "I don't have a channel to
steer that session directly"; message_bot reaches only other helpers. message_main_conversation now reaches the
running turn of the conversation that started it, the way the owner's Steer does, labelled as the helper's; with no
running turn nothing is sent, so a helper cannot keep starting main turns. Model-free."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from dream.bots.host import MAIN_CONVERSATION
from dream.core import policy, turn_origin
from dream.core.session_agents import SessionAgentHost
from dream.tools.bot_tools import BOT_TOOLS, message_main_conversation
from dream.tools.context import ToolContext, bind_context
from dream.tui.app import App


class Inbox:
    def __init__(self, session):
        self.session, self.open, self.sent = session, True, []

    async def submit(self, text, identifier, *, origin=None):
        self.sent.append((text, identifier, origin))
        return {'id': identifier, 'status': 'pending', 'origin': origin}


def _app(session='lead-session'):
    app = App.__new__(App)
    app.engine = SimpleNamespace(session_id=session, _steering_inbox=Inbox(session))
    app._ordinary_chat_active = True
    return app


async def test_the_helper_steers_only_a_running_turn_of_its_own_conversation():
    app = _app()
    receipt = await app._agent_steer('lead-session', 'Reviewer', 'run1', '  Stop retuning the scan.  ')
    (text, identifier, origin), = app.engine._steering_inbox.sent
    assert receipt['status'] == 'pending' and origin == turn_origin.AGENT == 'dream:agent'
    assert text.startswith('[From helper agent "Reviewer" (run run1), not the owner') and text.endswith('\nStop retuning the scan.')
    assert len(identifier) == 32 and not text.startswith('/')
    app._ordinary_chat_active = False                                     # idle: nothing is sent
    assert (await app._agent_steer('lead-session', 'Reviewer', 'run1', 'x'))['status'] == 'not_sent'
    app._ordinary_chat_active = True                                      # another session's turn: nothing is sent
    assert (await app._agent_steer('other-session', 'Reviewer', 'run1', 'x'))['status'] == 'not_sent'
    assert len(app.engine._steering_inbox.sent) == 1


async def test_steer_main_requires_the_current_binding(tmp_path):
    parent = SimpleNamespace(session_id='lead-session', workspace=str(tmp_path))
    calls = []

    async def steer(*args):
        calls.append(args)
        return {'status': 'pending'}

    host = SessionAgentHost(parent=lambda: parent, mode=lambda: 'auto', emit=lambda event: None,
                            root=tmp_path / 'agents', steer=steer)
    row = {'run_id': 'run1', 'session_id': 'lead-session', '_workspace': str(tmp_path), '_scope': 'scope',
           '_bot_id': 'agent-run1', 'name': 'Reviewer'}
    host._rows['run1'] = row
    host._bindings['run1'] = {'parent': parent}
    assert await host.steer_main('scope', 'agent-run1', 'advice') == {'status': 'pending'}
    assert calls == [('lead-session', 'Reviewer', 'run1', 'advice')]
    host._bindings['run1'] = {'parent': SimpleNamespace(session_id='lead-session', workspace=str(tmp_path))}
    with pytest.raises(ValueError, match='no longer belongs'):            # a replaced lead: refused
        await host.steer_main('scope', 'agent-run1', 'advice')
    assert len(calls) == 1


async def test_the_tool_sends_through_the_helper_channel_and_is_free_in_every_mode(tmp_path):
    assert message_main_conversation in BOT_TOOLS
    sent = []

    async def bot_send(receiver, text):
        sent.append((receiver, text))
        return {'status': 'pending'}

    context = ToolContext(store=None, working=None, browser=None, session_id='agent',  # type: ignore[arg-type]
                          workspace=tmp_path, bot=object(), bot_send=bot_send)
    with bind_context(context):
        result = await message_main_conversation.handler({'text': 'Use vmm for the DTB.'})
    assert json.loads(result['content'][0]['text']) == {'status': 'pending'}
    assert sent == [(MAIN_CONVERSATION, 'Use vmm for the DTB.')]
    plain = ToolContext(store=None, working=None, browser=None, session_id='main',  # type: ignore[arg-type]
                        workspace=tmp_path)
    with bind_context(plain):
        refused = await message_main_conversation.handler({'text': 'x'})
    assert refused.get('is_error') and 'Only a helper' in refused['content'][0]['text']
    for mode in policy.MODES:
        assert policy.decide('message_main_conversation', {'text': 'x'}, mode, tmp_path) == ('allow', '')
