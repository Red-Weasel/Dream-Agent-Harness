"""The container is untrusted: bound wire bytes before any HTTP decompression."""
import asyncio
import gzip
import json

import httpx
import pytest

from dream.bots import computer_runtime as module
from dream.bots.computer_runtime import ComputerError, DockerComputerRuntime
from test_bots_computer_runtime import adapter


class Wire(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.reads = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.reads += 1
            yield chunk

    async def aclose(self):
        self.closed = True


def gateway(tmp_path, monkeypatch, wire, headers=None):
    runtime = DockerComputerRuntime(tmp_path / 'computers')
    async def endpoint(_bot):
        return 'http://127.0.0.1:32123', 'fixture-admin'
    runtime._endpoint = endpoint
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, headers=headers, stream=wire)
    client = httpx.AsyncClient
    monkeypatch.setattr(module.httpx, 'AsyncClient', lambda **kwargs:
                        client(**kwargs, transport=httpx.MockTransport(handler)))
    return runtime, seen


async def test_compressed_gateway_response_rejected_before_any_decoder_or_body_read(tmp_path, monkeypatch):
    wire = Wire([gzip.compress(b'{"ok":true}')])
    runtime, seen = gateway(tmp_path, monkeypatch, wire, {'Content-Encoding': 'gzip'})
    with pytest.raises(ComputerError):
        await runtime._request('alpha', 'GET', '/health')
    assert wire.reads == 0 and wire.closed
    assert seen[0].headers['accept-encoding'] == 'identity'


async def test_raw_gateway_response_is_bounded_and_closed_on_overflow(tmp_path, monkeypatch):
    monkeypatch.setattr(module, 'MAX_RESPONSE', 64)
    wire = Wire([b' ' * 32] * 10)
    runtime, _ = gateway(tmp_path, monkeypatch, wire)
    with pytest.raises(ComputerError, match='limit'):
        await runtime._request('alpha', 'GET', '/observe', raw=True)
    assert wire.reads == 3 and wire.closed


async def test_identity_gateway_response_still_parses_normally(tmp_path, monkeypatch):
    wire = Wire([b'{"ok":', b'true}'])
    runtime, _ = gateway(tmp_path, monkeypatch, wire, {'Content-Encoding': 'identity'})
    assert await runtime._request('alpha', 'GET', '/health') == {'ok': True}
    assert wire.closed


@pytest.mark.parametrize('field,value', [
    ('CapAdd', ['SYS_ADMIN']),
    ('DeviceRequests', [{'Driver': 'nvidia', 'Capabilities': [['gpu']]}]),
    ('PidMode', 'host'), ('PidMode', 'container:foreign'),
    ('IpcMode', 'host'), ('IpcMode', 'container:foreign'),
    ('UTSMode', 'host'), ('UsernsMode', 'host'), ('CgroupnsMode', 'host'),
    ('SecurityOpt', ['no-new-privileges', 'seccomp=unconfined']),
    ('SecurityOpt', ['no-new-privileges', 'apparmor=unconfined']),
    ('VolumesFrom', ['foreign']), ('Binds', ['/private:/outside']),
])
async def test_owned_labels_cannot_authorize_weakened_container_config(adapter, field, value):
    runtime, docker = adapter
    await runtime.provision('alpha')
    name, _ = runtime._names('alpha')
    docker.containers[name]['HostConfig'][field] = value
    before = len(docker.calls)
    with pytest.raises(ComputerError):
        await runtime.provision('alpha')
    assert not any(call[:2] in (['container', 'start'], ['container', 'stop'], ['container', 'rm'])
                   for call in docker.calls[before:])


# ---- The gateway inside the computer image, in its one mode (kept from the removed protected-gateway tests,
# DREAM-731). Like the launcher tests, these run only where the image's dependency aiohttp is installed. ----

class ImageRequest:
    path = '/session'

    def __init__(self, data=None, method='POST', headers=None):
        self.data = data or {}
        self.method = method
        self.headers = headers or {}

    async def json(self):
        return self.data


@pytest.fixture
def image_gateway(monkeypatch):
    pytest.importorskip('aiohttp', reason='Gateway dependency is installed in the computer image')
    from dream.bots.computer_image import gateway
    monkeypatch.setattr(gateway, 'PROTECTED', False)
    monkeypatch.setattr(gateway, 'PROTECTED_BINDING', None)
    monkeypatch.setattr(gateway, 'SESSIONS', {})
    monkeypatch.setattr(gateway, 'MUTATION', asyncio.Lock())
    return gateway


async def test_image_gateway_keeps_browser_and_shell(image_gateway, monkeypatch):
    async def run(argv, **kwargs):
        return {'code': 0, 'stdout': b'{"ok":true}', 'stderr': b''}
    monkeypatch.setattr(image_gateway, 'run', run)
    assert json.loads((await image_gateway.browser(ImageRequest({'command': 'snapshot'}))).body)['ok']
    assert json.loads((await image_gateway.execute(ImageRequest({'argv': ['id']}))).body)['code'] == 0
    assert json.loads((await image_gateway.health(ImageRequest())).body)['login_required'] is False


async def test_image_gateway_boundary_rejects_unauthorized_before_handler(image_gateway, monkeypatch):
    from aiohttp import web
    request = ImageRequest(headers={'Authorization': 'Bearer wrong'})
    monkeypatch.setattr(image_gateway, 'ADMIN', 'a' * 32)
    async def forbidden(_):
        pytest.fail('Unauthorized handler called')
    with pytest.raises(web.HTTPUnauthorized):
        await image_gateway.boundary(request, forbidden)


async def test_image_gateway_http_requires_the_admin_token(image_gateway, monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setattr(image_gateway, 'ADMIN', 'a' * 32)
    async def run(argv, **kwargs):
        return {'code': 0, 'stdout': b'{"ok":true}', 'stderr': b''}
    monkeypatch.setattr(image_gateway, 'run', run)
    app = web.Application(middlewares=[image_gateway.boundary])
    app.router.add_post('/session', image_gateway.session)
    app.router.add_post('/browser', image_gateway.browser)
    async with TestClient(TestServer(app)) as client:
        assert (await client.post('/session', json={'control': True})).status == 401
        headers = {'Authorization': 'Bearer ' + image_gateway.ADMIN}
        response = await client.post('/session', json={'control': True}, headers=headers)
        assert response.status == 200 and (await response.json())['control'] is True
        assert (await client.post('/browser', json={'command': 'snapshot'}, headers=headers)).status == 200
