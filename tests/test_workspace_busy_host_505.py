"""A busy workspace host is not a dead one (DREAM-505).

The host answers one request at a time. While it probes a conversation that is mid-turn its accept queue can fill,
and a full queue refuses a connect instantly. That used to kill each conversation's terminal viewer and leave
"Reconnect" on a healthy conversation; a slow status report also left working conversations showing Ready.
"""
import io
import json
import os
import socket
import sys
import threading
import time
from urllib.error import HTTPError

import pytest

from dream.workspaces import client as client_module
from dream.workspaces import host as host_module
from dream.workspaces.client import Client, terminal_bridge
from dream.workspaces.host import Host
from dream.workspaces.registry import private_dir, write_private


def test_client_waits_out_a_full_host_queue(tmp_path):
    root = private_dir(tmp_path / 'state')
    write_private(root / 'auth', b'secret')
    path = str(root / 'host.sock')
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    os.chmod(path, 0o600)
    server.listen(1)
    held = []
    while True:                                   # fill the queue: the next connect is refused instantly
        filler = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        filler.settimeout(1)
        try:
            filler.connect(path)
            held.append(filler)
        except BlockingIOError:
            filler.close()
            break

    def serve():
        time.sleep(0.3)                            # the host is "busy" for a moment, then drains its queue
        for filler in held:
            filler.close()
        server.settimeout(5)
        while True:
            connection, _ = server.accept()
            with connection:
                connection.settimeout(1)
                try:
                    data = connection.recv(65536)
                except OSError:
                    continue
                if not data:
                    continue                       # one of the fillers
                connection.sendall(json.dumps({'ok': True, 'result': {'pong': True}}).encode() + b'\n')
                return

    threading.Thread(target=serve, daemon=True).start()
    try:
        assert Client(sys.executable, tmp_path, root)._call('ping') == {'pong': True}
    finally:
        server.close()


def _host():
    host = Host.__new__(Host)
    host.legacy_activity = set()
    return host


def test_host_asks_the_cheap_route_for_activity(monkeypatch):
    asked = []
    def session_get(base, token, route):
        asked.append(route)
        return {'workspace': '/w', 'run': {'finished': False, 'approval_pending': False}}
    monkeypatch.setattr(host_module, 'session_get', session_get)
    binding = {'base': 'http://127.0.0.1:1', 'token': 't', 'session_id': 's', 'backend_pid': 7}
    assert _host()._activity(binding)['run'] == {'finished': False, 'approval_pending': False}
    assert asked == ['/api/activity']


def test_host_falls_back_once_for_a_worker_without_the_route(monkeypatch):
    asked = []
    def session_get(base, token, route):
        asked.append(route)
        if route == '/api/activity':
            raise HTTPError(base + route, 404, 'Not Found', None, io.BytesIO())
        return {'workspace': '/w', 'run': None}
    monkeypatch.setattr(host_module, 'session_get', session_get)
    host = _host()
    binding = {'base': 'http://127.0.0.1:1', 'token': 't', 'session_id': 's', 'backend_pid': 7}
    assert host._activity(binding) == {'workspace': '/w', 'run': None}
    assert host._activity(binding) == {'workspace': '/w', 'run': None}
    assert asked == ['/api/activity', '/api/runtime', '/api/runtime']      # the 404 is remembered, not repeated
    newer = dict(binding, backend_pid=8)                                    # a recovered worker is asked afresh
    host._activity(newer)
    assert asked[-2:] == ['/api/activity', '/api/runtime']


def test_host_does_not_hide_a_real_failure_behind_the_fallback(monkeypatch):
    def session_get(base, token, route):
        raise HTTPError(base + route, 503, 'Busy', None, io.BytesIO())
    monkeypatch.setattr(host_module, 'session_get', session_get)
    with pytest.raises(HTTPError):
        _host()._activity({'base': 'http://127.0.0.1:1', 'token': 't', 'session_id': 's', 'backend_pid': 7})


class _FlakyHost:
    """Refuses twice the way a full accept queue does, then serves; the conversation then ends normally."""
    def __init__(self):
        self.refusals, self.served, self.status_calls = 2, 0, 0

    def status(self, ident):
        self.status_calls += 1
        return {'generation': 3, 'state': 'running' if self.served < 2 else 'stopped'}

    def terminal(self, ident, after):
        if self.refusals:
            self.refusals -= 1
            raise BlockingIOError(11, 'Resource temporarily unavailable')
        self.served += 1
        return {'next': after + 1, 'text': f'chunk{self.served} '}

    def resize(self, *args):
        pass

    def input(self, *args):
        pass


def test_terminal_viewer_survives_a_busy_host(monkeypatch, capsys):
    monkeypatch.setattr(client_module.os, 'isatty', lambda fd: False)
    clock = [0.0]
    def idle(readers, writers, errors, timeout=None):       # no keys typed; the wait still takes its time
        clock[0] += timeout or 0
        return [], [], []
    monkeypatch.setattr(client_module.select, 'select', idle)
    monkeypatch.setattr(client_module.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(client_module.time, 'sleep', lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    fake = _FlakyHost()
    terminal_bridge(fake, 'conversation', 3)            # returned normally: it did not die on the refusals
    assert capsys.readouterr().out.startswith('chunk1 chunk2 ')
    assert fake.refusals == 0
    assert fake.status_calls < fake.served + 4          # status is cached, not asked on every pass


def test_terminal_viewer_gives_up_when_the_host_is_really_gone(monkeypatch):
    monkeypatch.setattr(client_module.os, 'isatty', lambda fd: False)
    clock = [0.0]
    monkeypatch.setattr(client_module.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(client_module.time, 'sleep', lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    class Gone:
        def status(self, ident):
            raise ConnectionRefusedError(111, 'Connection refused')

    with pytest.raises(ConnectionRefusedError):
        terminal_bridge(Gone(), 'conversation', 3)
    assert clock[0] > 15                               # it kept trying for the grace period first
