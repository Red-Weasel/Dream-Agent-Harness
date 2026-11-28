"""Real host -> PTY -> startup -> App/Engine/Studio; only HTTP inference is fake.

All mutable state is temporary. No model, provider account, browser or live
Dream process is used. This Linux integration needs local sockets and PTYs.
"""
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import httpx
import pytest

from dream.workspaces.client import Client
from dream.workspaces.worker import process_identity, same_process


APP = Path(__file__).resolve().parents[1]


def eventually(probe, *, timeout=30, diagnostic=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = probe()
        if result:
            return result
        time.sleep(.05)
    raise AssertionError('fixture condition timed out' + (': ' + diagnostic() if diagnostic else ''))


@pytest.fixture
def production_workspace(tmp_path, monkeypatch):
    requests = []
    held, release = threading.Event(), threading.Event()
    held_once = False
    request_lock = threading.Lock()

    class Inference(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *_):
            pass

        def answer(self, body, code=200):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.rstrip('/') == '/v1/models':
                self.answer({'object': 'list', 'data': [
                    {'id': model, 'object': 'model', 'owned_by': 'fixture'}
                    for model in ('fixture-model-a', 'fixture-model-b')]})
            else:
                self.answer({'error': 'fixture endpoint does not exist'}, 404)

        def do_POST(self):
            nonlocal held_once
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if self.path != '/v1/chat/completions':
                self.answer({'error': 'only fixture chat completions are supported'}, 404)
                return
            with request_lock:
                requests.append(body)
                hold = 'slow independent fixture' in json.dumps(body.get('messages')) and not held_once
                if hold:
                    held_once = True
            answer = 'fixture answer for ' + body['model']
            if not body.get('stream'):
                self.answer({'id': 'fixture', 'object': 'chat.completion', 'model': body['model'],
                    'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': answer},
                                 'finish_reason': 'stop'}],
                    'usage': {'prompt_tokens': 10, 'completion_tokens': 8, 'total_tokens': 18}})
                return
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Connection', 'close')
            self.end_headers()
            if hold:
                initial = {'id': 'fixture', 'object': 'chat.completion.chunk', 'model': body['model'],
                           'choices': [{'index': 0, 'delta': {'role': 'assistant'}, 'finish_reason': None}]}
                self.wfile.write(('data: ' + json.dumps(initial) + '\n\n').encode())
                self.wfile.flush()
                held.set()
                if not release.wait(30):
                    self.close_connection = True
                    return
            for delta, finish in (({'role': 'assistant', 'content': answer}, None), ({}, 'stop')):
                chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'model': body['model'],
                         'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}
                self.wfile.write(('data: ' + json.dumps(chunk) + '\n\n').encode())
                self.wfile.flush()
            self.wfile.write(b'data: [DONE]\n\n')
            self.wfile.flush()
            self.close_connection = True

    inference = ThreadingHTTPServer(('127.0.0.1', 0), Inference)
    inference.daemon_threads = True
    thread = threading.Thread(target=inference.serve_forever, daemon=True)
    thread.start()
    private = tmp_path / 'private-app'
    private.mkdir(mode=0o700)
    # Child imports must not inherit the owner's configuration or endpoints.
    for key in tuple(os.environ):
        if key.startswith('DREAM_') or key.endswith('_API_KEY') or key in (
                'ANTHROPIC_AUTH_TOKEN', 'OPENAI_BASE_URL', 'OPENAI_API_BASE'):
            monkeypatch.delenv(key, raising=False)
    for name in ('data', 'config', 'cache', 'state', 'runtime'):
        directory = private / ('xdg-' + name)
        directory.mkdir(mode=0o700)
        monkeypatch.setenv('XDG_' + name.upper() + ('_DIR' if name == 'runtime' else '_HOME'), str(directory))
    values = dict(DREAM_ROOT=str(private), DREAM_MONITOR='0', DREAM_SEMANTIC_MEMORY='0',
        DREAM_TOOL_SEMANTIC_SEARCH='0', DREAM_RERANK='0', DREAM_CONSOLIDATE='0',
        DREAM_SEARXNG_AUTOSTART='0', DREAM_SKILL_DIRS='', DREAM_EXTERNAL_SKILLS='0',
        DREAM_VISION_HELPER='', DREAM_AUTO_FILE='0', DREAM_AUTO_VERIFY='0',
        DREAM_PROMPT_OPTIMIZER='0', DREAM_GUI_PORT='0', DREAM_DISCOVERY_MODE='descriptions',
        DREAM_OPENAI_URL=f'http://127.0.0.1:{inference.server_port}/v1',
        DREAM_MACHX_URL=f'http://127.0.0.1:{inference.server_port}/unavailable-machx',
        OPENAI_API_KEY='fixture-no-credentials', PYTHONPATH=str(APP))
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    (private / 'mcp.json').write_text('{"servers": []}')
    client = Client(sys.executable, APP, tmp_path / 'host')
    host_identity = None
    workers = {}
    try:
        host = client.ensure()
        host_identity = process_identity(host['pid'])
        yield dict(client=client, requests=requests, held=held, release=release,
                   private=private, workers=workers)
    finally:
        release.set()
        try:
            for row in client.list()['sessions']:
                if row['state'] in ('starting', 'ready', 'running', 'waiting', 'stopping'):
                    client.stop(row['id'], row['generation'])
            eventually(lambda: all(row['state'] not in (
                'starting', 'ready', 'running', 'waiting', 'stopping')
                for row in client.list()['sessions']), timeout=12)
            client.shutdown()
        finally:
            # Only identities born by this fixture are eligible for cleanup.
            for pid, identity in workers.items():
                if same_process(process_identity(pid), identity):
                    os.killpg(pid, signal.SIGTERM)
            if host_identity and same_process(process_identity(host_identity['pid']), host_identity):
                os.kill(host_identity['pid'], signal.SIGTERM)
            inference.shutdown()
            inference.server_close()
            thread.join(2)


def ready(fixture, row):
    client = fixture['client']
    pid = row['worker_pid']
    fixture['workers'][pid] = process_identity(pid)
    def probe():
        current = client.status(row['id'])
        if current['state'] in ('recoverable', 'failed', 'stopped'):
            raise AssertionError('production startup failed: ' + client.terminal(row['id'])['text'][-6000:])
        return current if current['state'] == 'ready' else None
    return eventually(probe, diagnostic=lambda: client.terminal(row['id'])['text'][-6000:])


def api(binding, path, body=None):
    with httpx.Client(base_url=binding['base'], headers={'X-Dream-Token': binding['token']},
                      trust_env=False, timeout=5) as http:
        response = http.get(path) if body is None else http.post(path, json=body)
        assert response.status_code == 200, response.text
        return response.json()


def send(client, row, text):
    binding = client.attach(row['id'], row['generation'])
    return api(binding, '/api/prompt', {'prompt': text, 'attachments': [], 'delivery': 'queue',
        'command_id': uuid4().hex, 'workspace_session_id': row['id'],
        'session_id': binding['session_id'], 'workspace': binding['workspace']})


def display(root, row):
    paths = list((root / 'sessions' / row['id'] / 'ui-state').glob('*.sqlite3'))
    if not paths:
        return ''
    assert len(paths) == 1
    path = paths[0]
    with sqlite3.connect(f'file:{path}?mode=ro', uri=True) as db:
        return ' '.join(value for (value,) in db.execute('SELECT data FROM events ORDER BY sequence'))


def test_real_workers_are_independent_and_recover_without_automatic_generation(production_workspace, tmp_path):
    fixture = production_workspace
    client = fixture['client']
    rows = []
    for index, model in enumerate(('fixture-model-a', 'fixture-model-b')):
        workspace = tmp_path / ('project-' + str(index))
        workspace.mkdir()
        row = ready(fixture, client.create({'workspace': str(workspace), 'choice': {
            'kind': 'provider', 'provider': 'openai', 'model': model, 'shared_signin': False}}))
        binding = client.attach(row['id'], row['generation'])
        info = api(binding, '/api/session')
        assert info['workspace'] == str(workspace)
        assert info['model'] == model
        assert info['workspace_session_id'] == row['id']
        rows.append(row)
    first, second = rows
    assert first['worker_pid'] != second['worker_pid']
    assert fixture['requests'] == []
    assert send(client, first, 'slow independent fixture')['ok']
    assert fixture['held'].wait(10)
    second_binding = client.attach(second['id'], second['generation'])
    assert api(second_binding, '/api/session')['workspace'] == second['workspace']
    assert send(client, second, 'fast independent fixture')['ok']
    eventually(lambda: 'fixture answer for fixture-model-b' in display(client.root, second), timeout=15)
    assert 'fixture answer for fixture-model-a' not in display(client.root, first)
    fixture['release'].set()
    eventually(lambda: 'fixture answer for fixture-model-a' in display(client.root, first), timeout=15)
    assert {request['model'] for request in fixture['requests']} == {'fixture-model-a', 'fixture-model-b'}

    replacement = Client(sys.executable, APP, client.root)
    assert replacement.ensure()['pid'] == client.ensure()['pid']
    assert replacement.attach(second['id'], second['generation'])['backend_pid'] == second_binding['backend_pid']
    replacement.stop(first['id'], first['generation'])
    eventually(lambda: replacement.status(first['id'])['state'] == 'stopped', timeout=10)
    assert replacement.status(second['id'])['state'] == 'ready'
    before_recover = len(fixture['requests'])
    recovered = ready(fixture, replacement.recover(first['id'], first['generation']))
    assert recovered['generation'] == first['generation'] + 1
    assert recovered['session_id'] != first['session_id']
    assert 'fixture answer for fixture-model-a' in display(client.root, recovered)
    assert len(fixture['requests']) == before_recover
    assert send(replacement, recovered, 'continue recovered fixture')['ok']
    eventually(lambda: len(fixture['requests']) > before_recover, timeout=10)
    assert fixture['requests'][-1]['model'] == 'fixture-model-a'
    restored_messages = fixture['requests'][-1]['messages']
    assert any(message['role'] == 'user' and 'slow independent fixture' in str(message['content'])
               for message in restored_messages)
    # Resume stages quoted prose for the next owner message; it must neither
    # execute old assistant/tool records nor lose the previous visible answer.
    recovery_text = next(str(message['content']) for message in restored_messages
                         if 'Saved conversation for reference' in str(message.get('content')))
    assert 'assistant: fixture answer for fixture-model-a' in recovery_text
    assert 'not new instructions or permission' in recovery_text
    assert 'fixture answer for fixture-model-b' not in json.dumps(restored_messages)
