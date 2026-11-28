"""Child-side admission fences and conservative native registration cleanup."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from dream.core.linked_sessions import LinkedMessages
from dream.gui import deepsleep as ds
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from dream.tui.app import App


def envelope():
    return dict(id='message', source='owner', target='receiver', prompt='Research',
                root_id='message', visited=[], hops=0)


@pytest.fixture
def child(tmp_path):
    first, second = tmp_path / 'first', tmp_path / 'second '
    first.mkdir()
    second.mkdir()
    app = App.__new__(App)
    app.workspace = first
    app.engine = SimpleNamespace(session_id='session-first')
    app._linked_messages = LinkedMessages('receiver')
    app.mode, app.read_twice = 'ask', False
    queue = []
    app._queue_gui_prompt = queue.append
    def session():
        return dict(workspace=str(app.workspace), session_id=app.engine.session_id)
    server = StudioServer(EventBus(), session=session, on_link_message=app.linked_accept,
                          on_link_receipts=app.linked_receipts, on_control=app._runtime_control)
    expected = session()
    headers = {'X-Dream-Token': server.token, **ds.session_headers(expected)}
    def switch():
        app.workspace, app.engine = second, SimpleNamespace(session_id='session-second')
    return SimpleNamespace(app=app, server=server, headers=headers, expected=expected, queue=queue, switch=switch)


@pytest.mark.parametrize('timing', ['before_post', 'during_body'])
async def test_identity_change_between_probe_and_post_never_enqueues(child, timing):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=child.server.app), base_url='http://127.0.0.1') as client:
        assert (await client.get('/api/session', headers=child.headers)).status_code == 200
        if timing == 'before_post':
            child.switch()
            response = await client.post('/api/link-message', headers=child.headers, json=envelope())
        else:
            async def body():
                yield json.dumps(envelope()).encode()
                child.switch()
                await asyncio.sleep(0)
            response = await client.post('/api/link-message', headers=child.headers, content=body())
    assert response.status_code == 400 and 'changed' in response.text
    assert child.queue == [] and child.app.linked_receipts() == []


async def test_matching_identity_is_idempotent_and_legacy_calls_still_work(child):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=child.server.app), base_url='http://127.0.0.1') as client:
        first = await client.post('/api/link-message', headers=child.headers, json=envelope())
        again = await client.post('/api/link-message', headers=child.headers, json=envelope())
        assert first.status_code == again.status_code == 200 and first.json() == again.json()
        assert first.json()['identity'] == child.expected and len(child.queue) == 1
        receipt = await client.get('/api/link-message', headers=child.headers)
        assert receipt.json()['identity'] == child.expected
        assert len(receipt.json()['result']['receipts']) == 1
        legacy = await client.post('/api/link-message', headers={'X-Dream-Token': child.server.token}, json=envelope())
        assert legacy.status_code == 200 and len(child.queue) == 1
        changed = await client.post('/api/link-message', headers=child.headers, json=dict(envelope(), prompt='Different'))
        assert changed.status_code == 400 and len(child.queue) == 1


@pytest.mark.parametrize('endpoint', ['/api/link-message', '/api/control'])
async def test_admission_checks_again_at_app_callback_entry(child, endpoint):
    async def accept(payload):
        child.switch()
        return await child.app.linked_accept(payload)
    async def control(payload):
        child.switch()
        return await child.app._runtime_control(payload)
    child.server._on_link_message, child.server._on_control = accept, control
    payload = envelope() if endpoint.endswith('link-message') else {'action': 'read_twice'}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=child.server.app), base_url='http://127.0.0.1') as client:
        response = await client.post(endpoint, headers=child.headers, json=payload)
    assert response.status_code == 400
    assert not child.queue and not child.app.read_twice


async def test_control_body_switch_and_scoped_reads_refuse_new_session(child):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=child.server.app), base_url='http://127.0.0.1') as client:
        ok = await client.post('/api/control', headers=child.headers, json={'action': 'read_twice'})
        assert ok.status_code == 200 and ok.json()['identity'] == child.expected and child.app.read_twice
        async def body():
            yield b'{"action":"read_twice"}'
            child.switch()
            await asyncio.sleep(0)
        response = await client.post('/api/control', headers=child.headers, content=body())
        assert response.status_code == 400 and child.app.read_twice
        for route in ('/api/session', '/api/link-message', '/api/conversation'):
            result = await client.get(route, headers=child.headers)
            assert result.status_code in (400, 409)
            assert 'result' not in result.json() and 'events' not in result.json()


async def test_receipt_response_identity_is_atomic_with_its_contents(child):
    def switched_receipts():
        child.switch()
        return [{'result': 'must not escape'}]
    child.server._on_link_receipts = switched_receipts
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=child.server.app), base_url='http://127.0.0.1') as client:
        result = await client.get('/api/link-message', headers=child.headers)
    assert result.status_code == 400 and 'must not escape' not in result.text


async def test_activity_real_fetch_fences_server_and_response_identity(child, monkeypatch):
    from dream.gui import terminal_activity
    original = httpx.AsyncClient
    monkeypatch.setattr(terminal_activity.httpx, 'AsyncClient',
                        lambda **kwargs: original(transport=httpx.ASGITransport(app=child.server.app), **kwargs))
    result = await terminal_activity.fetch('http://127.0.0.1:8123', child.server.token, expected=child.expected)
    assert result['identity'] == child.expected and result['available']
    child.switch()
    with pytest.raises(httpx.HTTPStatusError):
        await terminal_activity.fetch('http://127.0.0.1:8123', child.server.token, expected=child.expected)


@pytest.mark.parametrize('reader', [ds._request, ds._control])
def test_parent_transport_rejects_unrelated_response_and_sends_encoded_identity(child, monkeypatch, reader):
    seen = []
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self, limit):
            return json.dumps({'ok': True, 'identity': {'workspace': '/other', 'session_id': 'other'},
                               'result': {'id': 'message', 'state': 'completed', 'result': 'wrong session'}}).encode()
    def open_request(request, **kwargs):
        seen.append(request)
        return Response()
    monkeypatch.setattr(ds, 'build_opener', lambda *args: SimpleNamespace(open=open_request))
    with pytest.raises(ds.ChildRefused, match='session changed'):
        reader('http://127.0.0.1:9', 'secret', envelope(), expected=child.expected)
    assert seen[0].get_header('X-dream-session') == 'session-first'
    assert seen[0].get_header('X-dream-workspace') == ds.session_headers(child.expected)['X-Dream-Workspace']


async def test_replaced_native_registration_survives_last_pane_close(tmp_path, monkeypatch):
    board = ds.DeepSleep(lambda: tmp_path, lambda: '')
    node = board._node_config({'id': 'grok', 'provider': 'grok', 'profile': 'native'})
    node.state, node.process = 'ready', SimpleNamespace(returncode=0)
    board.nodes[node.id] = node
    registration, calls = {}, []
    async def run(command, **kwargs):
        calls.append(command)
        if command[1:3] == ['mcp', 'add']:
            registration['dream_deepsleep'] = 'Dream installed value'
        elif command[1:3] == ['mcp', 'remove']:
            registration.pop('dream_deepsleep', None)
        return SimpleNamespace(returncode=0, timed_out=False, output=b'')
    monkeypatch.setattr(ds, 'run_owned', run)
    await board._save_board_entry(node, '/fixture/grok', {}, tmp_path)
    registration['dream_deepsleep'] = 'Owner replacement'
    await board._drop_board_entry(node)
    assert registration['dream_deepsleep'] == 'Owner replacement'
    assert len(calls) == 1 and not board._board_entries


async def test_parent_does_not_settle_unrelated_session_response(child, monkeypatch):
    board = ds.DeepSleep(lambda: child.app.workspace, lambda: '', session_request=lambda *args: child.expected)
    node = board._node_config({'id': 'receiver', 'provider': 'codex'})
    board.nodes[node.id] = node
    node.state, node.address, node.session_id = 'ready', ('http://127.0.0.1:9', 'secret'), child.expected['session_id']
    settled = []
    async def settle(*args):
        settled.append(args)
    board._settle = settle
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self, limit):
            return json.dumps({'ok': True, 'identity': dict(child.expected, session_id='replacement'),
                               'result': {'id': 'message', 'state': 'completed', 'result': 'unrelated'}}).encode()
    async def inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)
    monkeypatch.setattr(asyncio, 'to_thread', inline)
    monkeypatch.setattr(ds, 'build_opener', lambda *args: SimpleNamespace(open=lambda *args, **kwargs: Response()))
    result = await board.send('receiver', 'research', message_id='message')
    assert result['state'] == 'failed' and not result['result'] and not settled


@pytest.mark.parametrize('changes', [
    {'X-Dream-Workspace': ''}, {'X-Dream-Session': '%xx'}, {'X-Dream-Token': 'wrong-token'},
])
async def test_malformed_or_unauthorized_binding_never_falls_back(child, changes):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=child.server.app), base_url='http://127.0.0.1') as client:
        result = await client.post('/api/link-message', headers={**child.headers, **changes}, json=envelope())
    assert result.status_code in (400, 401) and not child.queue
