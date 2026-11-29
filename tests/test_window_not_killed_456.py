"""DREAM-456: the desktop cannot end Dream's window on a keystroke; Dream records every freeze of its own window and
opens the window again if it is truly stuck.

GNOME's "not responding" box has Force Quit as its default button, and five windows in three days ended with
SIGKILL ("dream crashed for no reason")."""
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from dream import config
from dream.desktop import crash_log, launcher

ROOT = Path(__file__).resolve().parents[1]
PYTHON = Path('/usr/bin/python3')

WINDOW = r'''
import sys, time
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, GLib
from dream.desktop import x11_ping
win = Gtk.Window(title='ping fixture')
win.show_all()
end = time.monotonic() + 3
while time.monotonic() < end and not (win.get_window() and win.get_mapped()):
    Gtk.main_iteration_do(False)
xid = win.get_window().get_xid()
before = x11_ping.protocols(xid)
ok = x11_ping.opt_out(xid)
after = x11_ping.protocols(xid)
again = x11_ping.opt_out(xid)
print('before', ','.join(before)); print('after', ','.join(after)); print('ok', ok, again, flush=True)
'''

STUCK = r'''
import os, sys, time
os.environ['DREAM_WINDOW_ALIVE'] = sys.argv[1]
from gi.repository import GLib
from dream.desktop import crash_log
crash_log.watch_alive(interval=0.2, frozen_after=0.4, give_up_after=1.5)
loop = GLib.MainLoop()
def short_freeze():
    time.sleep(0.9)
    return False
def stuck_for_good():
    time.sleep(30)
    return False
GLib.timeout_add(300, short_freeze)
GLib.timeout_add(2200, stuck_for_good)
loop.run()
'''


def test_the_window_no_longer_answers_the_desktops_are_you_there(tmp_path):
    import system_gtk
    if not system_gtk.available() or not shutil.which('Xvfb'):
        pytest.skip('needs Xvfb and the system Python with GTK')
    display = ':93'
    server = subprocess.Popen(['Xvfb', display, '-screen', '0', '800x600x24', '-nolisten', 'tcp'],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            if Path('/tmp/.X11-unix/X93').exists():
                break
            time.sleep(0.05)
        env = {'DISPLAY': display, 'PYTHONPATH': str(ROOT), 'PATH': '/usr/bin:/bin', 'GDK_BACKEND': 'x11',
               'NO_AT_BRIDGE': '1', 'HOME': str(tmp_path)}
        result = subprocess.run([str(PYTHON), '-c', WINDOW], cwd=ROOT, env=env, text=True, capture_output=True,
                                timeout=60)
    finally:
        server.terminate()
        server.wait(timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    lines = dict(line.split(' ', 1) for line in result.stdout.splitlines())
    assert '_NET_WM_PING' in lines['before'].split(','), lines            # GTK lists it; this is what GNOME asks
    assert '_NET_WM_PING' not in lines['after'].split(','), lines
    assert 'WM_DELETE_WINDOW' in lines['after'].split(','), lines         # the close button still works
    assert lines['ok'] == 'True True', lines


def test_a_freeze_is_recorded_with_how_long_it_lasted_and_a_stuck_window_ends_itself(tmp_path):
    if not PYTHON.exists() or subprocess.run([str(PYTHON), '-c', 'from gi.repository import GLib']).returncode:
        pytest.skip('needs the system Python with GLib')
    alive = tmp_path / 'window.alive'
    result = subprocess.run([str(PYTHON), '-c', STUCK, str(alive)], cwd=ROOT, text=True, capture_output=True,
                            timeout=60, env={'PYTHONPATH': str(ROOT), 'PATH': '/usr/bin:/bin'})
    assert result.returncode == crash_log.EXIT_FROZEN, (result.returncode, result.stdout, result.stderr)
    record = (tmp_path / 'desktop-window-hang.log').read_text()
    assert 'short_freeze' in record and 'window answered again after about' in record, record
    assert 'stuck_for_good' in record and 'ending it so it can be opened again' in record, record
    assert record.count('every thread:') == 2, record                     # one set of stacks per freeze


def test_the_launcher_opens_the_window_again_only_after_a_stuck_or_crashed_window():
    assert launcher._reopen_after(crash_log.EXIT_FROZEN)
    assert launcher._reopen_after(-int(signal.SIGSEGV))
    for code in (0, 1, -int(signal.SIGKILL), -int(signal.SIGTERM), -int(signal.SIGINT), -int(signal.SIGHUP)):
        assert not launcher._reopen_after(code), code


def test_a_stuck_window_is_reopened_and_a_closed_one_is_not(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'LOG_DIR', tmp_path / 'logs-456')
    monkeypatch.setattr(launcher, 'gtk_python', lambda: sys.executable)
    monkeypatch.setenv('DISPLAY', ':0')
    codes = [crash_log.EXIT_FROZEN, -int(signal.SIGSEGV), 0]
    started = []

    class Window:
        def __init__(self, command, **kwargs):
            started.append(command)
            self.code = codes[len(started) - 1]

        def wait(self):
            return self.code
    monkeypatch.setattr(launcher.subprocess, 'Popen', Window)
    assert launcher.launch([]) == 0
    assert len(started) == 3
    log = (tmp_path / 'logs-456' / 'desktop-window.log').read_text()
    assert log.count('opening the window again') == 2, log
    # A window that keeps ending is not reopened for ever: three times in ten minutes.
    started.clear()
    codes[:] = [crash_log.EXIT_FROZEN] * 10
    assert launcher.launch([]) == crash_log.EXIT_FROZEN
    assert len(started) == 4
