import asyncio
from types import SimpleNamespace

import pytest

from dream.core.backends.base import Event
from dream.core.linked_sessions import LinkedMessages, current_envelope
from dream.tui.app import App


async def test_owner_prompts_keep_running_and_linked_deliveries_keep_their_ids():
    app = App.__new__(App)
    app._linked_messages = LinkedMessages('receiver')
    app._linked_capture = None
    app._gui_prompts = asyncio.Queue(maxsize=32)
    app._deferred_gui_prompt = None
    app._council_pending = None
    app.engine = SimpleNamespace()
    app.interrupted = False
    delivery = dict(id='delivery-1', source='sender', target='receiver', prompt='linked work',
                    root_id='root-1', visited=['sender'], hops=1)
    receipt = await app.linked_accept(delivery)
    seen = []

    async def turn(prompt, *, workflow=None):
        seen.append((prompt, current_envelope()))
        if app._linked_capture is not None:
            app._linked_capture.observe(Event('assistant_done', 'fake provider answer'))
            app._linked_capture.observe(Event('result', {'subtype': 'success'}))
        return True

    app._ask_turn = turn
    with pytest.raises(ValueError, match="Linked message text"):
        await app._ask("invalid\x00prompt")
    assert not seen
    assert len(app.linked_receipts()) == 1

    prompts = [f'ordinary request {number}' for number in range(130)]
    for prompt in prompts:
        assert await app._ask(prompt) is True

    assert [prompt for prompt, _ in seen] == prompts
    assert seen[126][1]['source'] == 'owner'
    assert all(envelope is None for _, envelope in seen[127:])
    assert len(app.linked_receipts()) == 128
    with pytest.raises(ValueError, match="receipt capacity"):
        await app.linked_accept({**delivery, 'id': 'delivery-2'})
    assert await app.linked_accept(delivery) == receipt
    assert len(app.linked_receipts()) == 128
    assert app._gui_prompts.qsize() == 1
