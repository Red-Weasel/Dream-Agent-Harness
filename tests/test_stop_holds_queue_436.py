"""DREAM-436: Stop stops the chat, not only the running turn. Messages the owner sent while Dream was working are
held until the owner sends or discards them (each used to start a new turn as soon as the previous one was stopped,
so the owner pressed Stop five times), and a press while a turn is still preparing is no longer lost."""
import asyncio
from types import SimpleNamespace

import pytest
from rich.console import Console

from dream.gui.bus import EventBus
from dream.tui.app import App, QueuedPrompt


@pytest.fixture
def app(tmp_path):
    obj = App.__new__(App)
    obj.workspace = tmp_path
    obj._gui_prompts = asyncio.Queue(maxsize=32)
    obj._deferred_gui_prompt = None
    obj._council_pending = None
    obj._interrupt_target = None
    obj._turn_interrupt_target = None
    obj.interrupted = False
    obj.bus = EventBus()
    obj.renderer = SimpleNamespace(console=Console(record=True), system=lambda text: None)
    return obj


async def test_stop_holds_the_owner_queue_until_send_or_discard(app):
    started = asyncio.Event()

    async def generation():
        started.set()
        await asyncio.Event().wait()

    turn = asyncio.create_task(app._run_turn(generation()))
    await asyncio.wait_for(started.wait(), 1)
    noted = 'just sit there\n\n[Dream, not from the user: the user has "Plan" open in the preview panel]'
    app._queue_gui_prompt(noted)
    app._queue_gui_prompt('ok pc is on')
    workflow = QueuedPrompt('guided task', 'a' * 32, 1, 1, str(app.workspace))
    app._queue_gui_prompt(workflow)

    result = await app._runtime_control({'action': 'interrupt'})
    assert result == {'interrupted': True, 'held': 2, 'held_preview': ['just sit there', 'ok pc is on']}
    await asyncio.wait_for(turn, 1)
    assert app.interrupted
    assert app._gui_prompts.get_nowait() is workflow and app._gui_prompts.empty()   # only owner messages are held

    assert await app._runtime_control({'action': 'release_held'}) == {'count': 2}
    assert [app._gui_prompts.get_nowait() for _ in range(2)] == [noted, 'ok pc is on'] and app._gui_prompts.empty()

    app._queue_gui_prompt('one more')
    assert (await app._runtime_control({'action': 'interrupt'}))['held'] == 1         # nothing running: still held
    assert await app._runtime_control({'action': 'discard_held'}) == {'count': 1}
    assert app._gui_prompts.empty() and await app._runtime_control({'action': 'release_held'}) == {'count': 0}


async def test_a_stop_while_the_turn_prepares_cancels_it_when_it_starts(app):
    app._ordinary_chat_active = True              # turn_start was published; its task is not made yet
    assert (await app._runtime_control({'action': 'interrupt'}))['interrupted'] is True
    ran = []

    async def generation():
        ran.append(True)

    assert await app._run_turn(generation()) is None
    assert app.interrupted and not ran and app._stop_requested is False
