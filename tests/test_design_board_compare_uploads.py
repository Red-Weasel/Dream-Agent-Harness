"""Comparison screenshot uploads stay bound to their originating conversation."""
import asyncio
from contextlib import suppress
import httpx
import pytest
from urllib.parse import quote

from dream.gui.bus import EventBus
from dream.gui.server import StudioServer


@pytest.fixture
async def upload(tmp_path):
    session = {'workspace': str(tmp_path), 'session_id': 'comparison-session'}
    server = StudioServer(EventBus(), session=lambda: session)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                base_url='http://127.0.0.1',
                                headers={'X-Dream-Token': server.token,
                                         'X-Dream-Workspace': str(tmp_path),
                                         'X-Dream-Session': session['session_id']}) as client:
        # Keep a clock tick for restricted runners whose selector misses a
        # worker-thread wakeup; requests still use the real storage thread.
        async def tick():
            while True:
                await asyncio.sleep(.01)
        heartbeat = asyncio.create_task(tick())
        try:
            yield client, server, session, tmp_path
        finally:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat


async def test_bound_upload_echoes_confirmed_identity_without_prompt(upload):
    client, server, session, workspace = upload
    response = await client.post('/api/upload?name=comparison.png', content=b'fixture bytes')
    assert response.status_code == 200
    assert response.json()['workspace'] == str(workspace)
    assert response.json()['session_id'] == session['session_id']
    assert (workspace / response.json()['path']).read_bytes() == b'fixture bytes'
    assert not server.bus.conversation.snapshot()['events']


@pytest.mark.parametrize('header,value,status', [
    ('X-Dream-Workspace', '/wrong-workspace', 409),
    ('X-Dream-Session', 'wrong-session', 409),
    ('X-Dream-Session', '', 400),
])
async def test_bound_upload_refuses_missing_or_wrong_identity(upload, header, value, status):
    client, server, _, workspace = upload
    response = await client.post('/api/upload?name=comparison.png', content=b'never saved',
                                 headers={header: value})
    assert response.status_code == status
    assert not (workspace / 'uploads').exists()
    assert server._uploads == {}


async def test_bound_upload_preserves_unicode_and_trailing_space_workspace(upload):
    client, _, session, workspace = upload
    target = workspace / '日本 % folder '
    target.mkdir()
    session['workspace'] = str(target)
    response = await client.post('/api/upload?name=comparison.png', content=b'fixture bytes',
                                 headers={'X-Dream-Workspace': quote(str(target), safe='')})
    assert response.status_code == 200
    assert response.json()['workspace'] == str(target)


@pytest.mark.parametrize('value', ['%nothex', '%FF', '%E3%81'])
async def test_bound_upload_rejects_malformed_identity_encoding(upload, value):
    client, server, _, workspace = upload
    response = await client.post('/api/upload?name=comparison.png', content=b'never saved',
                                 headers={'X-Dream-Workspace': value})
    assert response.status_code == 400
    assert server._uploads == {}
    assert not (workspace / 'uploads').exists()


@pytest.mark.parametrize('change', ['workspace', 'session_id'])
async def test_bound_upload_rechecks_after_stream_before_file_write(upload, change, tmp_path_factory):
    client, server, session, workspace = upload
    other = tmp_path_factory.mktemp('other-comparison')

    async def body():
        yield b'first bytes'
        session[change] = str(other) if change == 'workspace' else 'new-session'
        yield b'last bytes'

    response = await client.post('/api/upload?name=comparison.png', content=body())
    assert response.status_code == 409
    assert not (workspace / 'uploads').exists()
    assert not (other / 'uploads').exists()
    assert server._uploads == {}
