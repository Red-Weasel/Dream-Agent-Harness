import signal
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import mock_open

from dream.desktop import crash_log


def test_freeze_cleanup_signals_registered_helpers_only(tmp_path, monkeypatch):
    monkeypatch.setattr(crash_log, '_window_helpers', {}, raising=False)
    calls, exits = [], []
    clock = [0.0]
    home = SimpleNamespace(send_signal=lambda sig: calls.append(('home', sig)))
    loader = SimpleNamespace(send_signal=lambda sig: calls.append(('loader', sig)))
    bots = SimpleNamespace(send_signal=lambda sig: calls.append(('bots', sig)))
    x11 = SimpleNamespace(send_signal=lambda sig: calls.append(('x11', sig)))
    shared_host_pid = 123
    real_open = open

    def read_file(path, *args, **kwargs):
        if path == '/proc/self/task/main/children':
            return mock_open(read_data=str(shared_host_pid))()
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(crash_log.os, 'kill', lambda pid, sig: calls.append((pid, sig)))
    monkeypatch.setattr(crash_log.os, 'listdir', lambda path: ['main'])
    monkeypatch.setattr(crash_log, 'open', read_file, raising=False)
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(time, 'sleep', lambda _: clock.__setitem__(0, 10.0))
    monkeypatch.setattr(threading, 'Thread', lambda *, target, **_: SimpleNamespace(start=target))
    repository = SimpleNamespace(GLib=SimpleNamespace(timeout_add=lambda *_: None))
    monkeypatch.setitem(sys.modules, 'gi', SimpleNamespace(repository=repository))
    monkeypatch.setitem(sys.modules, 'gi.repository', repository)
    monkeypatch.setenv(crash_log.ALIVE_ENV, str(tmp_path / 'window.alive'))

    register = getattr(crash_log, 'register_window_helper', None)
    if register is not None:
        register('home', home)
        register('loader', loader, signal.SIGINT)
        register('bots', bots)
        register('x11', x11)
        retired = SimpleNamespace(send_signal=lambda sig: calls.append(('retired', sig)))
        register('finished', retired)
        crash_log.unregister_window_helper('finished', retired)
        crash_log.unregister_window_helper('x11', retired)  # stale completion cannot remove its replacement
    crash_log.watch_alive(frozen_after=2, give_up_after=5, exit=exits.append)

    assert all(pid != shared_host_pid for pid, _ in calls)
    assert calls == [('home', signal.SIGTERM), ('loader', signal.SIGINT),
                     ('bots', signal.SIGTERM), ('x11', signal.SIGTERM)]
    assert exits == [crash_log.EXIT_FROZEN]
