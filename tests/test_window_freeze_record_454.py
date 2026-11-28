"""DREAM-454: when the window ends abnormally the record says whether it had frozen, and a frozen main loop leaves
the stack it was stuck in.

2026-11-15 00:30:50 the window was killed by SIGKILL with memory free and nothing in the journal; whether it had
stopped answering (what the desktop offers to "Force Quit") was not known."""
import re
import subprocess
import time
from pathlib import Path

import pytest

from dream import config
from dream.desktop import launcher

FROZEN = r'''
import os, sys, time
os.environ['DREAM_WINDOW_ALIVE'] = sys.argv[1]
from gi.repository import GLib
from dream.desktop import crash_log
crash_log.watch_alive(interval=0.2, frozen_after=0.6)
assert 'DREAM_WINDOW_ALIVE' not in os.environ          # nothing the window starts inherits it
loop = GLib.MainLoop()
def stuck_in_a_long_call():
    time.sleep(1.8)
    return False
GLib.timeout_add(500, stuck_in_a_long_call)
GLib.timeout_add(2900, loop.quit)
loop.run()
print('ran', flush=True)
'''


def test_the_record_says_whether_the_window_had_frozen(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'LOG_DIR', tmp_path / 'window-logs')
    alive = tmp_path / 'window.alive'
    alive.write_text(str(time.time() - 42))
    launcher._record_end(-9, alive)
    alive.write_text(str(time.time()))
    launcher._record_end(-9, alive)
    launcher._record_end(-9, tmp_path / 'never-written.alive')
    lines = (tmp_path / 'window-logs' / 'desktop-window.log').read_text().splitlines()
    assert re.search(r'killed by SIGKILL; it had not answered for 4[12] s \(frozen', lines[0]), lines[0]
    assert lines[1].endswith('killed by SIGKILL; it was answering until then'), lines[1]
    assert lines[2].endswith('window was killed by SIGKILL'), lines[2]


def test_a_frozen_main_loop_leaves_where_it_was_stuck(tmp_path):
    python = Path('/usr/bin/python3')
    if not python.exists() or subprocess.run([str(python), '-c', 'from gi.repository import GLib']).returncode:
        pytest.skip('needs the system Python with GLib')
    root = Path(__file__).resolve().parents[1]
    alive = tmp_path / 'window.alive'
    result = subprocess.run([str(python), '-c', FROZEN, str(alive)], cwd=root, text=True, capture_output=True,
                            timeout=60, env={'PYTHONPATH': str(root), 'PATH': '/usr/bin:/bin'})
    assert result.returncode == 0 and 'ran' in result.stdout, result.stdout + result.stderr
    assert time.time() - float(alive.read_text()) < 30                    # the loop wrote the time again afterwards
    record = (tmp_path / 'desktop-window-hang.log').read_text()
    assert record.count('window has not answered for') == 1, record       # one record per freeze, not one a second
    assert 'stuck_in_a_long_call' in record, record
