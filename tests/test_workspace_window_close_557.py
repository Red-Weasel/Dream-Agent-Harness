"""Closing the desktop window (DREAM-557, from the Codex audit).

- "Stop all and close" closed the window after 30 seconds with a conversation still stopping.
- The limit on saving drafts at close was checked only inside the page's own answer, so a page that never answered
  kept the window from closing at all.

The window's code needs the system GTK bindings, so these run under the system Python, like the other window tests.
No window is opened: the two methods are called on a stand-in.
"""
import os
from pathlib import Path
import subprocess

import pytest

SCRIPT = r"""
from types import SimpleNamespace
import dream.desktop.workspace_window as ww

# ---- a page that never answers no longer blocks closing ----
timers = []
ww.GLib = SimpleNamespace(Error=ww.GLib.Error, timeout_add=lambda ms, fn, *a: timers.append((ms, fn)) or len(timers))

class Silent:
    def run_javascript(self, script, cancellable, callback, data):
        pass                                        # a frozen page: the callback never comes

results = []
window = SimpleNamespace(stopped=False)
ww.WorkspaceWindow._flush_before_close(window, Silent(), lambda view, saved: results.append(saved))
assert len([1 for ms, _ in timers if ms >= 5000]) == 1, timers       # a limit that runs by itself
for _, fn in list(timers):
    fn()
assert results == [False], results                                  # unconfirmed, and the close goes on
for _, fn in list(timers):
    fn()
assert results == [False], results                                  # reported once

class Answering:
    def run_javascript(self, script, cancellable, callback, data):
        if callback:
            callback(self, 'result', data)
    def run_javascript_finish(self, result):
        return SimpleNamespace(get_js_value=lambda: SimpleNamespace(to_string=lambda: 'saved'))

timers.clear(); results.clear()
ww.WorkspaceWindow._flush_before_close(window, Answering(), lambda view, saved: results.append(saved))
[fn for ms, fn in timers if ms < 5000][0]()
assert results == [True], results
for _, fn in list(timers):
    fn()                                                            # the limit firing later changes nothing
assert results == [True], results

# ---- Stop all and close ----
clock = [0.0]
ww.time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s))

class Client:
    def __init__(self, rows, list_error=None, shutdown_error=None):
        self.rows, self.list_error, self.shutdown_error, self.shut = rows, list_error, shutdown_error, 0
    def stop(self, ident, generation):
        self.rows[ident]['state'] = 'stopping'
    def list(self):
        if self.list_error:
            raise self.list_error
        return {'sessions': [dict(row) for row in self.rows.values()]}
    def shutdown(self):
        self.shut += 1
        if self.shutdown_error:
            raise self.shutdown_error

def stand_in(rows, shown, **client):
    said, closed = [], []
    window = SimpleNamespace(
        conversations={ident: ww.Conversation(row=rows[ident]) for ident in shown},
        client=Client(rows, **client), closing=False, rail_message=SimpleNamespace(set_text=said.append),
        destroy=lambda: closed.append(True), _async=lambda work, done: done(work(), None))
    return window, said, closed

rows = {'a': dict(id='a', generation=1, title='Long job', state='running')}
window, said, closed = stand_in(rows, ['a'])
ww.WorkspaceWindow._stop_all_saved(window)
assert not closed and window.closing is False, 'closed with a conversation still stopping'
assert 'Long job' in said[-1] and 'had not stopped' in said[-1], said
assert window.client.shut == 0
rows['a']['state'] = 'stopped'                                       # it ends; the same button now closes
ww.WorkspaceWindow._stop_all_saved(window)
assert closed == [True] and window.client.shut == 1

# a conversation outside this window does not hold it open (as before); the service stays up for it
rows = {'a': dict(id='a', generation=1, title='Mine', state='stopped'),
        'x': dict(id='x', generation=1, title='Elsewhere', state='running')}
window, said, closed = stand_in(rows, ['a'])
ww.WorkspaceWindow._stop_all_saved(window)
assert closed == [True] and window.client.shut == 0 and not said

# the service cannot say whether they stopped: the window stays open and says so
rows = {'a': dict(id='a', generation=1, title='Mine', state='running')}
window, said, closed = stand_in(rows, ['a'], list_error=ConnectionRefusedError())
ww.WorkspaceWindow._stop_all_saved(window)
assert not closed and 'did not confirm the stop' in said[-1], said

# the service leaving before it answers the shutdown is not a failure
rows = {'a': dict(id='a', generation=1, title='Mine', state='stopped')}
window, said, closed = stand_in(rows, ['a'], shutdown_error=ConnectionResetError())
ww.WorkspaceWindow._stop_all_saved(window)
assert closed == [True] and not said
print('PASS: window close')
"""


@pytest.mark.skipif(not Path('/usr/bin/python3').exists(), reason='system Python with GTK bindings')
def test_closing_the_window_waits_for_what_it_stopped_and_cannot_be_blocked_by_a_frozen_page():
    root = Path(__file__).resolve().parents[1]
    probe = subprocess.run(['/usr/bin/python3', '-c', 'import gi'], capture_output=True)
    if probe.returncode:
        pytest.skip('system Python has no GTK bindings')
    env = dict(os.environ, PYTHONPATH=str(root), NO_AT_BRIDGE='1')
    result = subprocess.run(['/usr/bin/python3', '-c', SCRIPT], cwd=root, env=env, capture_output=True, text=True,
                            timeout=60)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-4000:]
    assert 'PASS: window close' in result.stdout
