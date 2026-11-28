"""Real PTYs/processes with fake HTTP backends; no model, engine or live workspace."""
import json
import multiprocessing
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import pytest

from dream.workspaces.client import Client
from dream.workspaces.host import Host
from dream.workspaces.registry import Registry, private_dir, read_private, validate_request
from dream.workspaces.worker import Worker

APP = Path(__file__).resolve().parents[1]
FAKE = r'''
import json, os, sys, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit
request = json.loads(Path(sys.argv[1]).read_text())
session_name = 'fake-' + str(os.getpid())
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get('X-Dream-Token') != 'fixture-secret':
            self.send_error(403); return
        body = {'workspace': os.getcwd(), 'session_id': session_name}
        if self.path == '/api/runtime': body['run'] = None
        self.send_response(200); self.end_headers(); self.wfile.write(json.dumps(body).encode())
    def log_message(self, *args): pass
server = HTTPServer(('127.0.0.1', 0), Handler)
path = Path(os.environ['DREAM_DESKTOP_SESSION_FILE'])
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, 'w') as stream:
    json.dump({'pid': os.getpid(), 'url': 'http://127.0.0.1:' + str(server.server_port) + '/#token=fixture-secret'}, stream)
threading.Thread(target=server.serve_forever, daemon=True).start()
print(json.dumps({'cwd': os.getcwd(), 'model': request['choice']['model'], 'source': os.environ.get('DREAM_WORKSPACE_RECOVER_SESSION')}), flush=True)
for line in sys.stdin:
    if line.strip() == 'fresh': session_name = 'fresh-' + str(os.getpid())
    if line.strip() == 'size':
        print('controlling:%s' % (os.tcgetpgrp(0) == os.getpgrp()), flush=True)
        size = os.get_terminal_size(0)
        print('dimensions:%sx%s' % (size.lines, size.columns), flush=True)
    if line.strip() == 'die': os._exit(7)
    if line.strip() == 'flood':
        while True: os.write(1, b'x' * 32768)
    print('received:' + line.strip(), flush=True)
'''


def wait_for(function, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = function()
        if result:
            return result
        time.sleep(0.05)
    raise AssertionError('condition did not become true')


def serve_fake(root, script):
    def factory(command, workspace, env):
        return Worker([sys.executable, script, command[-2]], workspace, env)
    Host(sys.executable, APP, root, worker_factory=factory).serve()


@pytest.fixture
def runtime(tmp_path):
    root = tmp_path / 'host'
    private_dir(root)
    script = tmp_path / 'fake.py'
    script.write_text(FAKE)
    process = multiprocessing.get_context('spawn').Process(target=serve_fake, args=(root, str(script)))
    process.start()
    client = Client(sys.executable, APP, root)
    def ready():
        try:
            return client._call('ping')
        except (FileNotFoundError, ConnectionRefusedError):
            return False
    wait_for(ready)
    yield client, process
    try:
        for row in client.list()['sessions']:
            client.stop(row['id'], row['generation'])
        wait_for(lambda: all(r['state'] not in ('starting', 'ready', 'running', 'waiting', 'stopping') for r in client.list()['sessions']))
        client.shutdown()
    except (OSError, ValueError):
        pass
    process.join(3)
    if process.is_alive():
        process.terminate(); process.join(3)


def request(tmp_path, name='one', model='model-one'):
    workspace = tmp_path / name
    workspace.mkdir(exist_ok=True)
    return {'workspace': str(workspace), 'choice': {'kind': 'provider', 'provider': 'anthropic',
            'model': model, 'shared_signin': False}, 'effort': 'high'}


def ready_row(client, row):
    return wait_for(lambda: (r if (r := client.status(row['id']))['state'] == 'ready' else None))


def test_two_projects_independent_processes_and_client_drop(runtime, tmp_path):
    client, process = runtime
    one = ready_row(client, client.create(request(tmp_path), 'one'))
    two = ready_row(client, client.create(request(tmp_path, 'two', 'model-two'), 'two'))
    assert one['worker_pid'] != two['worker_pid']
    assert client.attach(one['id'], 1)['workspace'] != client.attach(two['id'], 1)['workspace']
    assert one['model'] == 'model-one' and two['model'] == 'model-two'
    assert 'fixture-secret' not in json.dumps(client.list())
    root = client.root
    del client
    replacement = Client(sys.executable, APP, root)
    assert replacement.ensure()['pid'] == process.pid
    replacement.stop(one['id'], 1)
    wait_for(lambda: replacement.status(one['id'])['state'] == 'stopped')
    assert replacement.status(two['id'])['state'] == 'ready'
    replacement.input(two['id'], 1, 'hello\n')
    wait_for(lambda: 'received:hello' in replacement.terminal(two['id'])['text'])


def test_crash_explicit_recovery_is_fenced_and_does_not_replay(runtime, tmp_path):
    client, _ = runtime
    row = ready_row(client, client.create(request(tmp_path), 'create'))
    backend_session = row['session_id']
    client.input(row['id'], 1, 'die\n')
    wait_for(lambda: client.status(row['id'])['state'] == 'recoverable')
    assert client.status(row['id'])['exit_code'] == 7
    assert client.status(row['id'])['session_id'] == backend_session
    recovered = ready_row(client, client.recover(row['id'], 1, 'recover'))
    assert recovered['generation'] == 2
    assert backend_session in client.terminal(row['id'])['text']
    with pytest.raises(ValueError, match='changed'):
        client.input(row['id'], 1, 'not-sent\n')
    with pytest.raises(ValueError, match='changed'):
        client.stop(row['id'], 1)
    assert client.recover(row['id'], 1, 'recover')['generation'] == 2
    assert 'received:die' not in client.terminal(row['id'])['text']


def test_idempotency_rejects_conflicting_payload(runtime, tmp_path):
    client, _ = runtime
    launch = request(tmp_path)
    row = client.create(launch, 'repeat')
    assert client.create(launch, 'repeat')['id'] == row['id']
    assert len(client.list()['sessions']) == 1
    launch['effort'] = 'low'
    with pytest.raises(ValueError, match='another operation'):
        client.create(launch, 'repeat')


def test_workspace_replacement_blocks_recovery(runtime, tmp_path):
    client, _ = runtime
    launch = request(tmp_path)
    row = ready_row(client, client.create(launch))
    client.stop(row['id'], 1)
    wait_for(lambda: client.status(row['id'])['state'] == 'stopped')
    Path(launch['workspace']).rename(tmp_path / 'old')
    Path(launch['workspace']).mkdir()
    with pytest.raises(ValueError, match='replaced'):
        client.recover(row['id'], 1)


def test_unauthorized_and_malformed_socket_requests(runtime, tmp_path):
    client, _ = runtime
    for payload in ({'op': 'list', 'auth': 'wrong'}, {'op': 'shell', 'auth': read_private(client.root / 'auth').decode()}):
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect(str(client.root / 'host.sock'))
            connection.sendall(json.dumps(payload).encode() + b'\n')
            response = json.loads(connection.recv(4096))
        assert response['ok'] is False
    assert client.list()['sessions'] == []
    for name in ('auth', 'registry.json', 'host.sock', 'host.lock'):
        assert (client.root / name).stat().st_mode & 0o077 == 0


def test_launch_rejects_model_loading_and_commands(runtime, tmp_path):
    client, _ = runtime
    launch = request(tmp_path)
    launch['choice']['kind'] = 'local'
    with pytest.raises(ValueError, match='already running'):
        client.create(launch)
    launch['choice']['kind'] = 'provider'
    launch['command'] = ['arbitrary']
    with pytest.raises(ValueError, match='Unsupported'):
        client.create(launch)
    assert client.list()['sessions'] == []


def test_discovery_symlink_and_hardlink_refused(runtime, tmp_path):
    client, _ = runtime
    row = ready_row(client, client.create(request(tmp_path)))
    path = Path(client.attach(row['id'], 1)['discovery'])
    original = path.with_name('original.json')
    path.rename(original)
    path.symlink_to(original)
    with pytest.raises(ValueError):
        client.attach(row['id'], 1)
    path.unlink()
    os.link(original, path)
    with pytest.raises(ValueError, match='Unsafe'):
        client.attach(row['id'], 1)
    path.unlink()
    original.rename(path)


def test_terminal_buffer_is_bounded_and_selection_persists(runtime, tmp_path):
    client, _ = runtime
    row = ready_row(client, client.create(request(tmp_path)))
    client.select(row['id'], 'nested')
    assert Registry(client.root).data['selection'] == {'id': row['id'], 'view': 'nested'}
    # Ring behavior without persisting any terminal content to registry.
    worker = object.__new__(Worker)
    worker.closed = True
    worker.text = 'abc'
    worker.offset = 100
    assert worker.terminal(1) == {'text': 'abc', 'next': 103, 'trimmed': True}
    assert worker.terminal(102)['text'] == 'c'
    assert 'received:' not in (client.root / 'registry.json').read_text()


def test_abandoned_registry_never_adopts_pid(tmp_path):
    root = tmp_path / 'host'
    registry = Registry(root)
    registry.data['sessions']['sample'] = {'id': 'sample', 'state': 'running', 'generation': 3,
                                         'worker_pid': os.getpid(), 'session_id': 'prior'}
    registry.save()
    registry.abandoned()
    assert registry.row('sample')['state'] == 'recoverable'
    assert registry.row('sample')['worker_pid'] is None
    assert registry.row('sample')['session_id'] == 'prior'


def test_private_root_symlink_and_hardlinked_registry_rejected(tmp_path):
    root = private_dir(tmp_path / 'private')
    link = tmp_path / 'link'
    link.symlink_to(root)
    with pytest.raises(ValueError):
        Registry(link)
    registry = Registry(root)
    registry.save()
    os.link(registry.path, root / 'second')
    with pytest.raises(ValueError):
        Registry(root)


def test_detached_real_host_survives_client_recreation(tmp_path):
    client = Client(sys.executable, APP, tmp_path / 'detached')
    root = client.root
    script = 'from dream.workspaces.client import Client; import json,sys; print(json.dumps(Client(sys.executable,sys.argv[1],sys.argv[2]).ensure()))'
    launched = subprocess.run([sys.executable, '-c', script, str(APP), str(root)], cwd=APP,
                             capture_output=True, text=True, check=True, timeout=10)
    host = json.loads(launched.stdout)
    assert host['pid'] != os.getpid()
    del client
    replacement = Client(sys.executable, APP, root)
    try:
        assert replacement.ensure() == host
        assert replacement.list()['sessions'] == []
    finally:
        replacement.shutdown()


def test_recover_requires_generation_and_never_adopts_live_orphan(runtime, tmp_path):
    from dream.workspaces.worker import process_identity
    client, _ = runtime
    row = ready_row(client, client.create(request(tmp_path)))
    with pytest.raises(ValueError, match='generation'):
        client._call('recover', id=row['id'])
    with pytest.raises(ValueError, match='generation'):
        client._call('attach', id=row['id'])
    # Simulate a prior host's durable metadata, including changed reparenting.
    host = Host(sys.executable, APP, tmp_path / 'orphan-state')
    saved = dict(Registry(client.root).row(row['id']))
    saved['state'] = 'recoverable'
    saved['worker_identity']['parent'] = -1
    host.registry.data['sessions'][row['id']] = saved
    with pytest.raises(ValueError, match='may still be running'):
        host.dispatch({'op': 'recover', 'id': row['id'], 'generation': 1})


def test_flood_does_not_starve_other_session_stop(runtime, tmp_path):
    client, _ = runtime
    one = ready_row(client, client.create(request(tmp_path)))
    two = ready_row(client, client.create(request(tmp_path, 'two')))
    client.input(one['id'], 1, 'flood\n')
    started = time.monotonic()
    client.stop(two['id'], 1)
    wait_for(lambda: client.status(two['id'])['state'] == 'stopped')
    assert time.monotonic() - started < 4
    assert len(client.terminal(one['id'])['text']) <= 262144


def test_deleted_active_workspace_still_stops(runtime, tmp_path):
    client, _ = runtime
    launch = request(tmp_path)
    row = ready_row(client, client.create(launch))
    Path(launch['workspace']).rmdir()
    client.stop(row['id'], 1)
    wait_for(lambda: client.status(row['id'])['state'] == 'stopped')


def test_registry_capacity_refuses_before_launch_and_preserves_previous_state(tmp_path):
    host = Host(sys.executable, APP, tmp_path / 'capacity')
    host.registry.data['requests'] = {str(i): {'digest': 'x', 'id': 'old'} for i in range(2048)}
    host.registry.save()
    original = host.registry.path.read_bytes()
    with pytest.raises(ValueError, match='capacity'):
        host.dispatch({'op': 'create', 'request': request(tmp_path), 'request_id': 'overflow'})
    assert host.workers == {}
    assert host.registry.path.read_bytes() == original
    assert Registry(host.root).data['sessions'] == {}
    assert host.registry.data['sessions'] == {}


def test_stop_does_not_signal_pid_reused_after_ancestry_check(monkeypatch):
    from types import SimpleNamespace
    from dream.workspaces import worker as mod
    owner = {'pid': 100, 'start': 1, 'boot': 'fixture', 'parent': 10}
    child = {'pid': 200, 'start': 2, 'boot': 'fixture', 'parent': 100}
    identities = {100: owner, 200: child}
    instance = object.__new__(Worker)
    instance.proc = SimpleNamespace(pid=100, poll=lambda: None)
    instance.identity = owner
    monkeypatch.setattr(mod, 'Path', lambda _: SimpleNamespace(iterdir=lambda: [SimpleNamespace(name='200')]))
    monkeypatch.setattr(mod, 'process_identity', lambda pid: identities.get(pid))
    monkeypatch.setattr(mod, 'descendant', lambda *_: True)
    def open_pidfd(pid):
        identities[pid] = {**child, 'start': 3, 'parent': 1}
        return 900
    signals = []
    closed = []
    monkeypatch.setattr(mod, 'os', SimpleNamespace(pidfd_open=open_pidfd, close=closed.append))
    monkeypatch.setattr(mod, 'signal', SimpleNamespace(SIGTERM=15, pidfd_send_signal=lambda *args: signals.append(args)))
    instance.stop()
    assert signals == [] and closed == [900]


def test_terminal_resize_forwarded_and_generation_fenced(runtime, tmp_path):
    client, _ = runtime
    row = ready_row(client, client.create(request(tmp_path)))
    client.resize(row['id'], 1, 23, 72)
    client.input(row['id'], 1, 'size\n')
    wait_for(lambda: 'dimensions:23x72' in client.terminal(row['id'])['text'])
    assert 'controlling:True' in client.terminal(row['id'])['text']
    with pytest.raises(ValueError, match='changed'):
        client.resize(row['id'], 0, 50, 100)
    for rows, cols in ((0, 100), (25, 1001), (True, 50), (25, '80')):
        with pytest.raises(ValueError, match='dimensions'):
            client.resize(row['id'], 1, rows, cols)


def test_fresh_context_updates_session_without_worker_restart(runtime, tmp_path):
    client, _ = runtime
    row = ready_row(client, client.create(request(tmp_path)))
    before = client.attach(row['id'], 1)
    client.input(row['id'], 1, 'fresh\n')
    wait_for(lambda: client.status(row['id'])['session_id'].startswith('fresh-'))
    after = client.attach(row['id'], 1)
    current = client.status(row['id'])
    assert after['session_id'] != before['session_id']
    assert after['identity'] == before['identity']
    assert after['base'] == before['base'] and after['token'] == before['token']
    assert current['generation'] == 1
    assert current['context_revision'] == row['context_revision'] + 1
    assert Registry(client.root).row(row['id'])['session_id'] == after['session_id']
