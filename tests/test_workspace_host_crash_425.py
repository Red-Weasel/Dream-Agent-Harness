"""SIGKILL an owned detached host; never adopt or replay its surviving worker.

The controller is a separate Linux child subreaper so orphan fixture processes
can be reaped reliably without changing the pytest runner's process settings.
"""
import ctypes
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import httpx
import pytest

from dream.workspaces.client import Client
from dream.workspaces.worker import process_identity, same_process


APP = Path(__file__).resolve().parents[1]
HOST_LAUNCHER = '''
import sys
from dream.workspaces.host import Host
from dream.workspaces.worker import Worker
def factory(command, workspace, env):
    return Worker([sys.executable, sys.argv[2], command[-2]], workspace, env)
Host(sys.executable, sys.argv[3], sys.argv[1], worker_factory=factory).serve()
'''
BACKEND = '''
import json, os, signal, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
request = json.loads(Path(sys.argv[1]).read_text())
session = 'fixture-' + str(os.getpid())
events = Path(os.environ['DREAM_FIXTURE_EVENTS'])
def record(kind, **data):
    with events.open('a') as stream:
        stream.write(json.dumps(dict(kind=kind, pid=os.getpid(), **data)) + '\\n')
signal.signal(signal.SIGHUP, signal.SIG_IGN)
signal.signal(signal.SIGTERM, lambda *_: record('term'))
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_GET(self):
        if self.headers.get('X-Dream-Token') != 'fixture-secret':
            self.send_error(403); return
        body = dict(workspace=os.getcwd(), session_id=session)
        if self.path == '/api/runtime': body['run'] = None
        encoded = json.dumps(body).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(encoded)))
        self.end_headers(); self.wfile.write(encoded)
    def do_POST(self):
        record('unexpected-post')
        self.send_error(400)
server = HTTPServer(('127.0.0.1', 0), Handler)
path = Path(os.environ['DREAM_DESKTOP_SESSION_FILE'])
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, 'w') as stream:
    json.dump(dict(pid=os.getpid(), url='http://127.0.0.1:' + str(server.server_port) + '/#token=fixture-secret'), stream)
record('launch', source=os.environ.get('DREAM_WORKSPACE_RECOVER_SESSION'))
server.serve_forever()
'''


def wait_for(probe, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = probe()
        if result:
            return result
        time.sleep(.03)
    raise AssertionError('owned crash fixture timed out')


def kill_exact(identity):
    """Never signal a recycled PID; pidfd binds the verified process birth."""
    if not identity or not same_process(process_identity(identity['pid']), identity):
        return
    try:
        fd = os.pidfd_open(identity['pid'])
    except ProcessLookupError:
        return
    try:
        if same_process(process_identity(identity['pid']), identity):
            signal.pidfd_send_signal(fd, signal.SIGKILL)
    finally:
        os.close(fd)


def reap(pid):
    def exited():
        try:
            return os.waitpid(pid, os.WNOHANG)[0] == pid
        except ChildProcessError:
            return process_identity(pid) is None
    wait_for(exited)


def scenario(root):
    # PR_SET_CHILD_SUBREAPER applies only to this disposable controller process.
    assert ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) == 0
    launcher = root / 'host_launcher.py'
    backend = root / 'fake_backend.py'
    launcher.write_text(HOST_LAUNCHER)
    backend.write_text(BACKEND)
    events_path = root / 'events.jsonl'
    env = {key: value for key, value in os.environ.items() if not key.startswith('DREAM_')}
    env.update(PYTHONPATH=str(APP), DREAM_ROOT=str(root / 'private-app'),
               DREAM_FIXTURE_EVENTS=str(events_path), DREAM_SEMANTIC_MEMORY='0')
    client = Client(sys.executable, APP, root / 'host')
    hosts, workers = [], []

    def launch_host():
        process = subprocess.Popen([sys.executable, str(launcher), str(client.root), str(backend), str(APP)],
            env=env, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)
        identity = process_identity(process.pid)
        assert identity is not None
        hosts.append((process, identity))
        def ready():
            if process.poll() is not None:
                raise AssertionError('detached fixture host exited during startup')
            try:
                return client._call('ping')['pid'] == process.pid
            except (FileNotFoundError, ConnectionRefusedError):
                return False
        wait_for(ready)
        return process, identity

    def events():
        return [json.loads(line) for line in events_path.read_text().splitlines()]

    try:
        original, host_birth = launch_host()
        workspace = root / 'project'
        workspace.mkdir()
        row = client.create({'workspace': str(workspace), 'choice': {
            'kind': 'provider', 'provider': 'openai', 'model': 'fixture-model', 'shared_signin': False}})
        worker_birth = process_identity(row['worker_pid'])
        assert worker_birth is not None
        workers.append(worker_birth)
        wait_for(lambda: client.status(row['id'])['state'] == 'ready')
        binding = client.attach(row['id'], row['generation'])
        assert [event['kind'] for event in events()] == ['launch']

        kill_exact(host_birth)
        assert original.wait(timeout=5) == -signal.SIGKILL
        assert same_process(process_identity(worker_birth['pid']), worker_birth)
        with httpx.Client(trust_env=False) as http:
            response = http.get(binding['base'] + '/api/session',
                headers={'X-Dream-Token': binding['token']}, timeout=2)
            assert response.status_code == 200
            assert response.json()['session_id'] == binding['session_id']

        replacement, replacement_birth = launch_host()
        assert replacement_birth != host_birth
        abandoned = client.status(row['id'])
        assert abandoned['state'] == 'recoverable'
        assert abandoned['generation'] == row['generation']
        assert abandoned['worker_pid'] is None
        assert abandoned['session_id'] == binding['session_id']
        with pytest.raises(ValueError, match='not running'):
            client.attach(row['id'], row['generation'])
        with pytest.raises(ValueError):
            client.input(row['id'], row['generation'], 'must not replay\n')
        # DREAM-565: the conversation says why it cannot be recovered yet, without anyone pressing Stop.
        wait_for(lambda: 'does not stop a process it did not start' in (client.status(row['id'])['error'] or ''))
        client.stop(row['id'], row['generation'])
        assert same_process(process_identity(worker_birth['pid']), worker_birth)
        assert 'does not stop a process it did not start' in client.status(row['id'])['error']   # DREAM-557
        with pytest.raises(ValueError, match='Previous process may still be running'):
            client.recover(row['id'], row['generation'])
        assert [event['kind'] for event in events()] == ['launch']

        kill_exact(worker_birth)
        reap(worker_birth['pid'])
        assert process_identity(worker_birth['pid']) is None
        recovered = client.recover(row['id'], row['generation'])
        recovered_birth = process_identity(recovered['worker_pid'])
        assert recovered_birth is not None
        workers.append(recovered_birth)
        wait_for(lambda: client.status(row['id'])['state'] == 'ready')
        assert recovered['generation'] == row['generation'] + 1
        assert recovered_birth != worker_birth
        assert [event['kind'] for event in events()] == ['launch', 'launch']
        assert events()[-1]['source'] == binding['session_id']
        print('PASS: crash fenced, survivor untouched, recovery explicit after old birth exited')
    finally:
        # Kill/reap only this fixture's recorded births. No process-name kills.
        for process, identity in hosts:
            kill_exact(identity)
            process.wait(timeout=5)
        for identity in workers:
            kill_exact(identity)
            reap(identity['pid'])
            assert process_identity(identity['pid']) is None


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux pidfd, PTY and subreaper integration')
def test_host_crash_never_adopts_signals_or_replays_surviving_worker(tmp_path):
    env = dict(os.environ, PYTHONPATH=str(APP))
    result = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--scenario', str(tmp_path)],
                            env=env, cwd=APP, capture_output=True, text=True, timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.startswith('PASS: crash fenced')


if __name__ == '__main__':
    assert len(sys.argv) == 3 and sys.argv[1] == '--scenario'
    scenario(Path(sys.argv[2]))
