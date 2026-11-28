"""Source authority and disclosure across real registry/discovery boundaries."""
import asyncio
import json

import pytest

from dream import config, plugins
from dream.bots import apps
from test_mcp_registry import isolated  # noqa: F401

RESOURCE = 'https://resource.example.invalid/mcp'
METADATA = 'https://resource.example.invalid/protected-resource'
ISSUER = 'https://issuer.example.invalid/tenant'


def encoded(value):
    return json.dumps(value).encode()


class ScriptedHTTP:
    def __init__(self, *, hold=None, entered=None, wrong_resource=False):
        self.calls = []
        self.hold, self.entered = hold, entered
        self.wrong_resource = wrong_resource

    async def get(self, url, **options):
        from dream.core.app_oauth_http import HTTPResult
        await options['authorize']()
        self.calls.append((url, options))
        if url == RESOURCE:
            if self.entered:
                self.entered.set()
            if self.hold:
                await self.hold.wait()
            return HTTPResult(401, (('www-authenticate',
                f'Bearer resource_metadata="{METADATA}", scope="files:read"'),))
        if url == METADATA:
            return HTTPResult(200, (('content-type', 'application/json'),), encoded({
                'resource': 'https://resource.example.invalid' if self.wrong_resource else RESOURCE,
                'authorization_servers': [ISSUER], 'scopes_supported': ['metadata:read'],
            }))
        if url == 'https://issuer.example.invalid/.well-known/oauth-authorization-server/tenant':
            return HTTPResult(200, (('content-type', 'application/json'),), encoded({
                'issuer': ISSUER,
                'authorization_endpoint': 'https://login.example.invalid/private-authorize-path',
                'token_endpoint': 'https://token.example.invalid/private-token-path',
                'response_types_supported': ['code'],
                'token_endpoint_auth_methods_supported': ['none'],
                'code_challenge_methods_supported': ['S256'],
                'scopes_supported': ['admin:all'],
            }))
        pytest.fail('Discovery requested an unexpected fallback endpoint')


async def managed():
    return (await apps.add_connection(apps.connection_spec('remote', 'http', RESOURCE)))['server']


async def test_discovery_does_not_resolve_existing_credentials_or_disclose_private_metadata(isolated, monkeypatch):
    from dream.core.app_oauth_discovery import discover_connection
    from dream.core import app_credentials
    await managed()
    document = json.loads(isolated.read_text())
    document['servers'][0]['headers'] = {'Authorization': 'Bearer PRIVATE-fixture-secret'}
    isolated.write_text(json.dumps(document))
    row = apps.listing()['servers'][0]
    monkeypatch.setattr(app_credentials, 'default_store', lambda: pytest.fail('Discovery accessed the keyring'))
    http = ScriptedHTTP()
    result = await discover_connection('remote', row['revision'], client=http)
    public = result.public()
    assert list(public['scopes']) == ['files:read']
    assert public['resource_host'] == 'resource.example.invalid'
    assert result.descriptor is not None and len(http.calls) == 3
    for private in ('PRIVATE-fixture-secret', 'private-token-path', 'private-authorize-path', 'admin:all'):
        assert private not in json.dumps(public) + repr(result)
    assert all('headers' not in options for _, options in http.calls)


async def test_source_replacement_while_probe_awaits_prevents_metadata_requests(isolated):
    from dream.core.app_oauth_discovery import discover_connection, OAuthDiscoveryError
    row = await managed()
    hold, entered = asyncio.Event(), asyncio.Event()
    http = ScriptedHTTP(hold=hold, entered=entered)
    task = asyncio.create_task(discover_connection('remote', row['revision'], client=http))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await apps.edit_connection('remote', row['revision'], apps.connection_spec('remote', 'http', 'https://replacement.example.invalid/mcp'))
        hold.set()
        with pytest.raises(OAuthDiscoveryError):
            await task
        assert len(http.calls) == 1
    finally:
        hold.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_advertised_parent_resource_cannot_be_masked_by_fallback(isolated):
    from dream.core.app_oauth_discovery import discover_connection, OAuthDiscoveryError
    row = await managed()
    http = ScriptedHTTP(wrong_resource=True)
    with pytest.raises(OAuthDiscoveryError):
        await discover_connection('remote', row['revision'], client=http)
    assert [url for url, _ in http.calls] == [RESOURCE, METADATA]


async def test_legacy_synthetic_identity_is_not_managed_admission(isolated):
    from dream.core.app_oauth_discovery import discover_connection, OAuthDiscoveryError
    from dream.mcp_client import load_config
    isolated.write_text(json.dumps({'servers': [{'name': 'legacy', 'transport': 'http', 'url': RESOURCE}]}))
    bound = load_config(isolated)[0][0]
    assert bound.get('connection_id') and bound.get('revision')
    assert 'connection_id' not in bound and 'revision' not in bound
    http = ScriptedHTTP()
    row = apps.listing()['servers'][0]
    with pytest.raises(OAuthDiscoveryError):
        await discover_connection('legacy', row['revision'], client=http)
    assert not http.calls


async def test_plugin_with_real_managed_fields_is_not_a_root_connection(isolated):
    from dream.core.app_oauth_discovery import discover_connection, OAuthDiscoveryError
    path = config.PLUGINS_DIR / 'fixture'
    path.mkdir(parents=True)
    (path / 'plugin.yaml').write_text('name: fixture\ndescription: Test\nenabled: false\n')
    (path / 'mcp.json').write_text(json.dumps({'servers': [{
        'name': 'plugin-remote', 'transport': 'http', 'url': RESOURCE,
        'connection_id': 'a' * 32, 'revision': 'b' * 32,
    }]}))
    plugins.load()
    row = apps.listing()['servers'][0]
    http = ScriptedHTTP()
    with pytest.raises(OAuthDiscoveryError):
        await discover_connection('plugin-remote', row['revision'], client=http)
    assert not http.calls


async def test_stale_owner_revision_is_rejected_before_probe(isolated):
    from dream.core.app_oauth_discovery import discover_connection, OAuthDiscoveryError
    row = await managed()
    await apps.delete_connection('remote', row['revision'])
    await managed()
    http = ScriptedHTTP()
    with pytest.raises(OAuthDiscoveryError):
        await discover_connection('remote', row['revision'], client=http)
    assert not http.calls


async def test_actual_socket_probe_closes_endless_sse_after_headers(monkeypatch):
    from dream.core.app_oauth_http import DiscoveryHTTP
    received, tasks = [], set()
    closed = asyncio.Event()
    async def serve(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            received.append(await reader.readuntil(b'\r\n\r\n'))
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n')
            await writer.drain()
            # A legitimate SSE response has no body EOF until the client closes.
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
            closed.set()
            tasks.discard(task)
    server = await asyncio.start_server(serve, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    url = f'http://127.0.0.1:{port}/mcp'
    monkeypatch.setenv('HTTP_PROXY', 'http://127.0.0.1:1')
    async def authorize():
        return True
    try:
        async with asyncio.timeout(2):
            result = await DiscoveryHTTP().get(url, role='resource', resource_url=url,
                                               authorize=authorize, headers_only=True)
            assert result.status == 200 and result.body == b''
            await closed.wait()
        assert len(received) == 1 and b'GET /mcp HTTP/1.1\r\n' in received[0]
        assert b'authorization:' not in received[0].lower() and b'cookie:' not in received[0].lower()
    finally:
        server.close()
        await server.wait_closed()
        for task in tuple(tasks):
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_real_source_change_during_dns_refuses_connector(isolated):
    from dream.core.app_oauth_http import DiscoveryHTTP
    from dream.mcp_registry import check_current
    row = await managed()
    bound = await apps.snapshot_connection('remote', row['revision'])
    checks, resolutions, connections = [], [], []
    async def authorize():
        current = await check_current(bound)
        checks.append(current)
        return current
    async def resolve(host, port):
        resolutions.append((host, port))
        await apps.edit_connection('remote', row['revision'], apps.connection_spec(
            'remote', 'http', 'https://replacement.example.invalid/mcp'))
        return ['8.8.8.8']
    async def connect(*args):
        connections.append(args)
        pytest.fail('A stale source reached the socket connector')
    client = DiscoveryHTTP(resolver=resolve, connector=connect)
    with pytest.raises(Exception):
        await client.get(RESOURCE, role='resource', resource_url=RESOURCE, authorize=authorize,
                         headers_only=True)
    assert resolutions == [('resource.example.invalid', 443)]
    assert checks[0] and checks[-1] is False and not connections


async def test_production_numeric_connector_keeps_tls_hostname_and_host(tmp_path, monkeypatch):
    import shutil
    import ssl
    import subprocess
    from dream.core import app_oauth_http
    from dream.core.app_oauth_http import DiscoveryHTTP
    openssl = shutil.which('openssl')
    if openssl is None:
        pytest.skip('Private TLS fixture requires OpenSSL')
    certificate, key = tmp_path / 'fixture.crt', tmp_path / 'fixture.key'
    subprocess.run([openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                    '-keyout', str(key), '-out', str(certificate), '-days', '1',
                    '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost'],
                   check=True, timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(certificate, key)
    names, requests, tasks = [], [], set()
    server_context.set_servername_callback(lambda _socket, name, _context: names.append(name))
    monkeypatch.setattr(app_oauth_http.certifi, 'where', lambda: str(certificate))
    async def serve(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            requests.append(await reader.readuntil(b'\r\n\r\n'))
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 11\r\nContent-Type: application/json\r\n\r\n{"ok":true}')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            tasks.discard(task)
    server = await asyncio.start_server(serve, '127.0.0.1', 0, ssl=server_context)
    port = server.sockets[0].getsockname()[1]
    url = f'https://localhost:{port}/mcp'
    async def resolve(host, selected_port):
        assert host == 'localhost' and selected_port == port
        return ['127.0.0.1']
    async def authorize():
        return True
    try:
        result = await DiscoveryHTTP(resolver=resolve).get(url, role='resource', resource_url=url,
                                                         authorize=authorize)
        assert result.status == 200 and json.loads(result.body) == {'ok': True}
        assert names == ['localhost']
        assert len(requests) == 1 and f'host: localhost:{port}\r\n'.encode() in requests[0].lower()
    finally:
        server.close()
        await server.wait_closed()
        await asyncio.gather(*tasks, return_exceptions=True)
