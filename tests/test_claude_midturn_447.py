"""DREAM-447: Claude reads a message the owner sends while it works; a stopped turn leaves nothing behind.

The owner, 2026-11-14: [feedback]. A scripted client stands in for the CLI: the
order of its messages is the order observed live on CLI 2.1.325 / SDK 0.2.152 (a message sent during a tool call is
echoed right after the tool result and answered in the same turn; one sent as the turn ends is echoed at the start of
a follow-up turn with its own result; a stopped turn still ends with an aborted result). No model, no process."""
import asyncio
import uuid
from contextlib import aclosing

import pytest
from claude_agent_sdk import AssistantMessage, ClaudeSDKClient, ResultMessage, TextBlock, UserMessage

from dream.core.backends import anthropic
from dream.core.backends.anthropic import AnthropicBackend


def terminal(subtype='success', reason='completed', is_error=False):
    return ResultMessage(subtype=subtype, duration_ms=10, duration_api_ms=5, is_error=is_error, num_turns=1,
                         session_id='fixture', total_cost_usd=0.25, usage={'input_tokens': 1, 'output_tokens': 1},
                         terminal_reason=reason)


def says(text):
    return AssistantMessage(content=[TextBlock(text)], model='fixture')


class ScriptedClient:
    def __init__(self):
        self.queue, self.sent, self.interrupts = asyncio.Queue(), [], 0
        self.on_query = self.on_interrupt = None

    async def query(self, prompt):
        if isinstance(prompt, str):
            self.sent.append(prompt)
        else:
            async for message in prompt:
                self.sent.append(message)
        if self.on_query:
            self.on_query(self.sent[-1])

    async def receive_messages(self):
        while True:
            yield await self.queue.get()

    async def receive_response(self):
        async with aclosing(ClaudeSDKClient.receive_response(self)) as response:
            async for message in response:
                yield message

    async def interrupt(self):
        self.interrupts += 1
        if self.on_interrupt:
            self.on_interrupt()


@pytest.fixture
def claude():
    backend = AnthropicBackend(system_prompt='', mcp_server=None, preapproved_tool_ids=[], agents=None,
                               permission_cb=None, model=None)
    backend.client = ScriptedClient()
    return backend, backend.client


async def collect(stream):
    events = []
    async with aclosing(stream) as items:
        async for event in items:
            events.append(event)
    return events


def texts(events):
    return ' '.join(str(event.data) for event in events if event.kind != 'result')


async def started(backend):
    for _ in range(200):
        if backend._accepting_steers:
            return
        await asyncio.sleep(0.005)
    raise AssertionError('the turn never started')


async def test_message_sent_mid_turn_is_read_and_answered_in_the_same_turn(claude):
    backend, client = claude
    turn = asyncio.create_task(collect(backend.ask('do the work')))
    await started(backend)
    receipt = await backend.steer_live('what is 2+3?', 'ab' * 16)
    assert receipt == {'id': 'ab' * 16, 'status': 'pending',
                       'say': 'Sent. Claude reads it as soon as its current step finishes.'}
    wire = client.sent[-1]
    assert wire['message'] == {'role': 'user', 'content': 'what is 2+3?'} and wire['uuid'] == str(uuid.UUID(hex='ab' * 16))
    for message in (UserMessage(content='what is 2+3?', uuid=wire['uuid']), says('DONE and 5'), terminal()):
        client.queue.put_nowait(message)
    events = await turn
    steering = [event.data for event in events if event.kind == 'steering']
    assert steering == [{'id': 'ab' * 16, 'status': 'submitted', 'say': 'Claude has read your message.'}]
    results = [event.data for event in events if event.kind == 'result']
    assert len(results) == 1 and results[0]['is_error'] is False and 'DONE and 5' in texts(events)
    assert not backend._steers and not backend._accepting_steers and backend._unread_turns == 0
    with pytest.raises(ValueError, match='not in a turn'):
        await backend.steer_live('too late', 'cd' * 16)


async def test_message_sent_as_the_turn_ends_gets_its_follow_up_turn(claude):
    backend, client = claude
    turn = asyncio.create_task(collect(backend.ask('do the work')))
    await started(backend)
    await backend.steer_live('and one more thing', 'ab' * 16)
    key = client.sent[-1]['uuid']
    for message in (says('FIRST PART'), terminal()):                      # the turn ended before Claude read it
        client.queue.put_nowait(message)
    for message in (UserMessage(content='and one more thing', uuid=key), says('FOLLOW UP'), terminal()):
        client.queue.put_nowait(message)
    events = await turn
    results = [event.data for event in events if event.kind == 'result']
    assert len(results) == 1 and results[0]['total_cost_usd'] == 0.5 and results[0]['num_turns'] == 2
    assert 'FIRST PART' in texts(events) and 'FOLLOW UP' in texts(events)
    assert [event.data['status'] for event in events if event.kind == 'steering'] == ['submitted']
    assert client.queue.empty() and backend._unread_turns == 0


async def test_stopped_turn_is_read_off_before_the_next_prompt(claude):
    backend, client = claude
    turn = asyncio.create_task(collect(backend.ask('long work')))
    await started(backend)
    turn.cancel()
    await asyncio.gather(turn, return_exceptions=True)
    assert backend._unread_turns == 1
    client.on_interrupt = lambda: client.queue.put_nowait(
        terminal(subtype='error_during_execution', reason='aborted_tools', is_error=True))
    await backend.interrupt()
    assert client.interrupts == 1

    def answer(prompt):
        if prompt == 'second':
            for message in (says('SECOND ANSWER'), terminal()):
                client.queue.put_nowait(message)
    client.on_query = answer
    events = await collect(backend.ask('second'))
    results = [event.data for event in events if event.kind == 'result']
    assert len(results) == 1 and results[0]['is_error'] is False and results[0]['subtype'] == 'success'
    assert 'SECOND ANSWER' in texts(events) and backend._unread_turns == 0 and client.queue.empty()


async def test_message_claude_had_not_read_when_stopped_is_reported_not_lost_silently(claude):
    backend, client = claude
    turn = asyncio.create_task(collect(backend.ask('long work')))
    await started(backend)
    await backend.steer_live('did you check the logs?', 'ab' * 16)
    turn.cancel()
    await asyncio.gather(turn, return_exceptions=True)
    client.on_interrupt = lambda: client.queue.put_nowait(
        terminal(subtype='error_during_execution', reason='aborted_tools', is_error=True))
    await backend.interrupt()
    client.on_query = lambda prompt: [client.queue.put_nowait(m) for m in (says('OK'), terminal())] if prompt == 'next' else None
    events = await collect(backend.ask('next'))
    notes = [event.data for event in events if event.kind == 'system']
    assert len(notes) == 1 and 'did you check the logs?' in notes[0] and 'not delivered' in notes[0]
    assert [event.data['is_error'] for event in events if event.kind == 'result'] == [False]


def test_options_ask_for_readable_thinking_and_the_read_echo():
    options = anthropic.sdk_options(system_prompt='', mcp_servers={}, preapproved_tool_ids=[], agents=None,
                                    can_use_tool=None, model=None, effort=None, cwd='.')
    assert options.extra_args == {'thinking-display': 'summarized', 'replay-user-messages': None}
