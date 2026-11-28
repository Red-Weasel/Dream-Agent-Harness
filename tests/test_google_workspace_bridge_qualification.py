"""Opt-in qualification of the separately installed pinned Google bridge.

Set DREAM_GOOGLE_BRIDGE_PYTHON to its isolated Python. All OAuth clients here are
synthetic; these tests never authorize Google or access an owner's account.
"""
import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import time

import httpx
import pytest

PYTHON = os.environ.get('DREAM_GOOGLE_BRIDGE_PYTHON')
pytestmark = pytest.mark.skipif(not PYTHON, reason='separate workspace-mcp 2.1.0 environment required')
SERVICES = ['gmail', 'calendar', 'drive', 'docs', 'sheets', 'slides']
DISABLED = ['get_gmail_message_content', 'get_gmail_attachment_content', 'get_drive_file_download_url',
            'get_page_thumbnail', 'debug_docs_runtime_info', 'debug_table_structure',
            'get_drive_shareable_link']
FLAGS = ['--transport', 'streamable-http', '--read-only', '--tools', *SERVICES,
         '--disabled-tools', *DISABLED]
SCOPES = {'openid', 'https://www.googleapis.com/auth/userinfo.email',
          'https://www.googleapis.com/auth/userinfo.profile',
          *(f'https://www.googleapis.com/auth/{name}.readonly' for name in
            ['gmail', 'calendar', 'drive', 'documents', 'spreadsheets', 'presentations'])}


@pytest.fixture
def bridge(tmp_path):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    base = f'http://127.0.0.1:{port}'
    client = tmp_path / 'synthetic-client.json'
    client.write_text(json.dumps({'installed': {
        'client_id': 'qualification.apps.googleusercontent.com',
        'client_secret': 'synthetic-only',
        'auth_uri': 'https://accounts.google.com/o/oauth2/auth',
        'token_uri': 'https://oauth2.googleapis.com/token',
        'redirect_uris': ['http://localhost']}}))
    client.chmod(0o600)
    env = {'HOME': str(tmp_path), 'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8',
           'GOOGLE_CLIENT_SECRET_PATH': str(client),
           'WORKSPACE_MCP_HOST': '127.0.0.1', 'WORKSPACE_MCP_BASE_URI': 'http://127.0.0.1',
           'WORKSPACE_MCP_PORT': str(port), 'MCP_ENABLE_OAUTH21': 'true',
           'WORKSPACE_MCP_OAUTH_PROXY_STORAGE_BACKEND': 'disk',
           'WORKSPACE_MCP_OAUTH_PROXY_DISK_DIRECTORY': str(tmp_path / 'proxy'),
           'FASTMCP_SERVER_AUTH_GOOGLE_JWT_SIGNING_KEY': 'synthetic-independent-signing-key-0123456789',
           'WORKSPACE_MCP_ALLOWED_CLIENT_REDIRECT_URIS': 'http://127.0.0.1:*/oauth/callback/*',
           'WORKSPACE_MCP_CREDENTIALS_DIR': str(tmp_path / 'tokens'),
           'WORKSPACE_MCP_LOG_DIR': str(tmp_path / 'logs'),
           'WORKSPACE_ATTACHMENT_DIR': str(tmp_path / 'attachments'),
           'WORKSPACE_MCP_LOG_LEVEL': 'ERROR', 'OTEL_SDK_DISABLED': 'true'}
    with (tmp_path / 'server.log').open('w+') as log:
        process = subprocess.Popen([str(Path(PYTHON).with_name('workspace-mcp')), *FLAGS],
                                   env=env, cwd=tmp_path, stdout=log, stderr=log)
        try:
            with httpx.Client(trust_env=False, timeout=1) as http:
                for _ in range(150):
                    if process.poll() is not None:
                        log.seek(0)
                        pytest.fail(log.read()[-2500:])
                    try:
                        if http.get(base + '/health').status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(.05)
                else:
                    pytest.fail('Synthetic bridge did not become healthy')
                yield base, http, env
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def test_authenticated_http_contract_and_readonly_scopes(bridge):
    base, http, _ = bridge
    assert http.get(base + '/health').json()['version'] == '2.1.0'
    for headers in ({}, {'Authorization': 'Bearer invalid-qualification-token'}):
        assert http.get(base + '/mcp', headers=headers).status_code == 401
    response = http.get(base + '/mcp')
    assert 'resource_metadata=' in response.headers['www-authenticate']
    resource = http.get(base + '/.well-known/oauth-protected-resource/mcp').json()
    assert resource['resource'] == base + '/mcp'
    assert set(resource['scopes_supported']) == SCOPES
    issuer = http.get(base + '/.well-known/oauth-authorization-server').json()
    assert issuer['token_endpoint_auth_methods_supported'] == ['none', 'private_key_jwt']
    assert issuer['code_challenge_methods_supported'] == ['S256']


@pytest.mark.asyncio
async def test_real_dream_discovery_and_registration_without_google_authorization(bridge, tmp_path, monkeypatch):
    from dream import config
    from dream.core.app_oauth_discovery import discover_connection
    from dream.core.app_oauth_broker import AppOAuthBroker
    base, _, _ = bridge
    path = tmp_path / 'mcp.json'
    revision = '2' * 32
    path.write_text(json.dumps({'servers': [{'name': 'google-qualification', 'transport': 'http',
        'url': base + '/mcp', 'connection_id': '1' * 32, 'revision': revision}]}))
    monkeypatch.setattr(config, 'MCP_CONFIG_PATH', path)
    from dream.mcp_client import load_config
    from dream.mcp_registry import revision as source_revision
    revision = source_revision(load_config(path)[0][0])
    result = await discover_connection('google-qualification', revision)
    assert set(result.public()['scopes']) == SCOPES
    assert result.public()['registration']['dynamic_advertised']
    async def authorize():
        return None
    broker = AppOAuthBroker(None, None)
    client_id, approved = await broker._register(result.descriptor,
        'http://127.0.0.1:32123/oauth/callback/qualification', authorize)
    assert client_id and set(approved) == SCOPES
    await broker.close()


def test_missing_and_wrong_google_callback_state_cannot_authorize(bridge):
    base, http, _ = bridge
    for query in ('code=synthetic', 'code=synthetic&state=unregistered'):
        response = http.get(base + '/oauth2callback?' + query)
        assert response.status_code >= 400


def test_actual_catalog_excludes_write_download_and_legacy_auth_tools(bridge):
    _, _, env = bridge
    code = '''import main,asyncio,json,sys
async def catalog():
 tools=await main.server.list_tools()
 print('CATALOG='+json.dumps([{'name':t.name,'parameters':t.parameters} for t in tools]))
main.server.run=lambda **kwargs:asyncio.run(catalog())
sys.argv=['workspace-mcp']+json.loads(sys.argv[1])
main.main()
'''
    env = dict(env)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        env['WORKSPACE_MCP_PORT'] = str(sock.getsockname()[1])
    env['WORKSPACE_MCP_OAUTH_PROXY_DISK_DIRECTORY'] += '-catalog'
    result = subprocess.run([PYTHON, '-c', code, json.dumps(FLAGS)], env=env,
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr[-2000:]
    tools = json.loads(next(line[8:] for line in result.stdout.splitlines() if line.startswith('CATALOG=')))
    names = {tool['name'] for tool in tools}
    assert len(names) == 27
    assert {'search_gmail_messages', 'get_events', 'search_drive_files', 'get_doc_content',
            'read_sheet_values', 'get_presentation'} <= names
    assert not names.intersection(DISABLED + ['start_google_auth', 'send_gmail_message',
        'create_event', 'delete_drive_file', 'update_sheet_values', 'create_document'])
    assert all('user_google_email' not in tool['parameters'].get('properties', {}) for tool in tools)
