"""DREAM-593: an approval request must survive the history a slow view is sent in place of the events it missed.

A view's event queue holds 512 events. A view that falls further behind is sent the whole display history again, and
both the Chat and the Nested page drop their approval cards when history arrives (history carries no approval
requests). A new connection is then sent every waiting request again; the replacement history was not followed by
them, so the owner's approval card vanished while the model was still waiting for the answer.

These tests drive the server's real stream (StudioServer._websocket) past the real queue bound with a request
waiting, and read what the view is sent. No browser, no model.
"""
import asyncio
import json

import httpx

from dream.core.backends.base import Event
from dream.gui.bus import DEFAULT_MAXSIZE, EventBus
from dream.gui.server import StudioServer

CHOICES = {'y': 'Allow once', 'n': 'Deny'}


class View:
    """A page's end of the stream: an ASGI WebSocket peer without sockets. While `reading` is cleared the server's
    send waits, as it does on a view that has stopped reading."""
    def __init__(self, token):
        self.query_params = {'token': token, 'history': '1'}
        self.messages, self.incoming = asyncio.Queue(), asyncio.Queue()
        self.reading, self.stalled = asyncio.Event(), asyncio.Event()
        self.reading.set()

    async def accept(self):
        pass

    async def send_text(self, text):
        if not self.reading.is_set():
            self.stalled.set()
        await self.reading.wait()
        await self.messages.put(json.loads(text))

    async def receive(self):
        return await self.incoming.get()

    async def next(self):
        return await asyncio.wait_for(self.messages.get(), 2)


async def _until(check):
    for _ in range(500):
        if check():
            return
        await asyncio.sleep(0)
    raise AssertionError('the fixture never reached the expected state')


async def _connected():
    srv = StudioServer(EventBus())
    view = View(srv.token)
    stream = asyncio.create_task(srv._websocket(view))
    assert (await view.next())['kind'] == 'hello'
    assert (await view.next())['kind'] == 'history'
    return srv, view, stream


async def _stall(srv, view):
    """The view stops reading: the server stays in the send of this one event while the rest queues up."""
    view.reading.clear()
    srv.bus.publish(Event('system', 'held'))
    await asyncio.wait_for(view.stalled.wait(), 2)


def _overflow(srv):
    """Publish past the queue bound, so the oldest queued events are discarded."""
    for _ in range(DEFAULT_MAXSIZE + 8):
        srv.bus.publish(Event('text_delta', 'x'))
    (queue,) = srv.bus._subscribers
    assert queue.dropped
    return queue


async def _close(view, stream, *requests):
    for request in requests:
        request.cancel()
    await asyncio.gather(*requests, return_exceptions=True)
    await view.incoming.put({'type': 'websocket.disconnect'})
    await asyncio.wait_for(stream, 2)


async def test_a_waiting_request_follows_the_replacement_history_and_can_be_answered():
    srv, view, stream = await _connected()
    pending = None
    try:
        await _stall(srv, view)
        pending = asyncio.create_task(srv.request_permission('run_bash', {'command': 'pwd'}, 'Run a command', CHOICES))
        await _until(lambda: srv._permissions)
        (identifier,) = srv._permissions
        queue = _overflow(srv)
        # the request's own event was among those discarded: the view never received it
        assert all(event.kind != 'permission' for event in queue._items)
        view.reading.set()
        assert (await view.next())['data'] == 'held'
        replacement = await view.next()
        assert replacement['kind'] == 'history'
        assert all(row['kind'] != 'permission' for row in replacement['data']['events'])
        srv.bus.publish(Event('system', 'after the replacement'))
        asked = await view.next()
        # sent as a new connection is sent it: the whole request, without a place in the live stream
        assert asked == {'kind': 'permission', 'data': {
            'id': identifier, 'tool': 'run_bash', 'input': {'command': 'pwd'},
            'reason': 'Run a command', 'choices': CHOICES}}
        assert (await view.next())['data'] == 'after the replacement'
        # and it is still the request the model waits on: the card's answer reaches it
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=srv.app), base_url='http://127.0.0.1') as http:
            reply = await http.post('/api/permission', headers={'X-Dream-Token': srv.token},
                                    json={'id': asked['data']['id'], 'choice': 'y'})
        assert reply.status_code == 200
        assert await asyncio.wait_for(pending, 2) == 'y'
        closed = await view.next()
        assert (closed['kind'], closed['data']) == ('permission_done', {'id': identifier})
    finally:
        await _close(view, stream, *([pending] if pending else []))
    assert srv.bus.subscriber_count == 0


async def test_only_requests_still_waiting_follow_the_replacement_history():
    srv, view, stream = await _connected()
    requests = []
    try:
        for path in ('a.txt', 'b.txt'):
            requests.append(asyncio.create_task(
                srv.request_permission('write_file', {'path': path}, 'Allow file edit', CHOICES)))
        shown = [await view.next(), await view.next()]      # both cards were on the page
        assert [message['kind'] for message in shown] == ['permission', 'permission']
        await _stall(srv, view)
        _overflow(srv)
        view.reading.set()
        # The owner's answer to the second request lands (what /api/permission does) before its request has
        # closed: it is no longer waiting, so it must not be shown again.
        srv._permissions[shown[1]['data']['id']][1].set_result('n')
        assert (await view.next())['data'] == 'held'
        assert (await view.next())['kind'] == 'history'     # the page drops both cards here
        srv.bus.publish(Event('system', 'after the replacement'))
        after = []
        while (message := await view.next()).get('data') != 'after the replacement':
            after.append(message)
        assert [message for message in after if message['kind'] == 'permission'] == [
            {'kind': 'permission', 'data': shown[0]['data']}]
        assert await asyncio.wait_for(requests[1], 2) == 'n'
        assert not requests[0].done()                       # the first is still waiting, and its card is back
    finally:
        await _close(view, stream, *requests)
    assert srv.bus.subscriber_count == 0
