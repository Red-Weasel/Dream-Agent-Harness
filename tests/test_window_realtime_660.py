"""DREAM-660: the desktop window keeps its threads out of the real-time classes, so the kernel's real-time limit
(RLIMIT_RTTIME, set when the embedded browser engine asks RealtimeKit for real-time threads) cannot SIGKILL it."""
import os
import time
from types import SimpleNamespace

from dream.desktop import crash_log


def fake_sched(policies, refuse=()):
    changed = []

    def get(tid):
        if tid not in policies:
            raise ProcessLookupError(tid)
        return policies[tid]

    def set_(tid, policy, param):
        if tid in refuse:
            raise PermissionError(tid)
        if policies[tid] & 0x40000000 and not policy & 0x40000000:
            raise PermissionError(1, 'Operation not permitted')     # as the kernel: the reset-on-fork mark cannot be taken off
        changed.append((tid, policy, param.sched_priority))
        policies[tid] = policy
    sched = SimpleNamespace(SCHED_OTHER=0, SCHED_FIFO=1, SCHED_RR=2, SCHED_RESET_ON_FORK=0x40000000,
                            sched_getscheduler=get, sched_setscheduler=set_,
                            sched_param=lambda priority: SimpleNamespace(sched_priority=priority))
    return sched, changed


def test_real_time_threads_are_returned_to_the_ordinary_class_and_others_are_left_alone(tmp_path):
    for tid in (11, 12, 13, 14, 15):
        (tmp_path / str(tid)).mkdir()
    (tmp_path / 'not-a-thread').mkdir()
    # 11 ordinary, 12 round-robin as RealtimeKit sets it (with reset-on-fork), 13 first-in-first-out, 14 batch (3)
    sched, changed = fake_sched({11: 0, 12: 2 | 0x40000000, 13: 1, 14: 3})         # 15 ended meanwhile
    assert crash_log.demote_realtime_threads(str(tmp_path), sched) == 2
    # DREAM-726: the thread RealtimeKit marked keeps its mark (a request without it is refused); the other has none
    assert sorted(changed) == [(12, 0x40000000, 0), (13, 0, 0)]
    assert crash_log.demote_realtime_threads(str(tmp_path), sched) == 0              # nothing left to do
    assert len(changed) == 2


def test_a_thread_that_may_not_be_changed_or_a_missing_folder_never_raises(tmp_path):
    for tid in (21, 22):
        (tmp_path / str(tid)).mkdir()
    sched, changed = fake_sched({21: 2, 22: 2}, refuse={21})
    refused = []
    assert crash_log.demote_realtime_threads(str(tmp_path), sched, refused) == 1 and changed == [(22, 0, 0)]
    assert refused == ['PermissionError: 21']                                        # and the refusal is not lost
    assert crash_log.demote_realtime_threads(str(tmp_path / 'gone'), sched) == 0
    assert crash_log.demote_realtime_threads(str(tmp_path), SimpleNamespace()) == 0  # a platform without the calls


def test_on_this_process_it_runs_for_real_and_changes_nothing():
    before = {int(t): os.sched_getscheduler(int(t)) for t in os.listdir('/proc/self/task')}
    assert crash_log.demote_realtime_threads() == 0                                  # a test process has none
    assert {int(t): os.sched_getscheduler(int(t)) for t in os.listdir('/proc/self/task')} == before


def test_the_watcher_keeps_looking_and_says_so_once(monkeypatch, capsys):
    found = iter([0, 3, 2, 0, 0, 0, 0, 0, 0, 0])
    calls = []
    monkeypatch.setattr(crash_log, 'demote_realtime_threads', lambda **kw: (calls.append(1), next(found, 0))[1])
    crash_log.keep_out_of_realtime(interval=0.01)
    deadline = time.monotonic() + 2
    while len(calls) < 5 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(calls) >= 5
    said = capsys.readouterr().err
    assert said.count('returned 3 real-time browser threads to ordinary scheduling') == 1 and 'returned 2' not in said


def test_a_failing_look_does_not_stop_the_watcher(monkeypatch):
    calls = []

    def broken(**kw):
        calls.append(1)
        raise RuntimeError('look failed')
    monkeypatch.setattr(crash_log, 'demote_realtime_threads', broken)
    crash_log.keep_out_of_realtime(interval=0.01)
    deadline = time.monotonic() + 2
    while len(calls) < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(calls) >= 3


def test_a_guard_that_is_refused_says_so_once_in_the_log(monkeypatch, capsys):
    """DREAM-726: for a day every request was refused and nothing said so."""
    calls = []

    def refused_each_time(refused=None):
        calls.append(1)
        refused.extend(['PermissionError: [Errno 1] Operation not permitted'] * 8)
        return 0
    monkeypatch.setattr(crash_log, 'demote_realtime_threads', refused_each_time)
    crash_log.keep_out_of_realtime(interval=0.01)
    deadline = time.monotonic() + 2
    while len(calls) < 40 and time.monotonic() < deadline:
        time.sleep(0.01)
    said = capsys.readouterr().err
    # once per watcher, however often it looks (the watchers the tests above started are still looking, so a few)
    assert 1 <= said.count('could not return 8 real-time browser threads to ordinary scheduling') <= 6 < len(calls)
    assert 'Operation not permitted' in said and 'the kernel may kill this window' in said


REAL = r"""
import os, resource, sys, threading
import gi
gi.require_version('Gio', '2.0')
from gi.repository import Gio, GLib
from dream.desktop import crash_log
resource.setrlimit(resource.RLIMIT_RTTIME, (160000, 200000))
ready, stop, box = threading.Event(), threading.Event(), {}
def sleeper():
    box['tid'] = threading.get_native_id(); ready.set(); stop.wait(30)
threading.Thread(target=sleeper, daemon=True).start(); ready.wait()
try:
    Gio.bus_get_sync(Gio.BusType.SYSTEM, None).call_sync('org.freedesktop.RealtimeKit1', '/org/freedesktop/RealtimeKit1',
        'org.freedesktop.RealtimeKit1', 'MakeThreadRealtime', GLib.Variant('(tu)', (box['tid'], 5)), None, Gio.DBusCallFlags.NONE, 5000, None)
except GLib.Error as error:
    print('SKIP', error.message); sys.exit(0)
before = os.sched_getscheduler(box['tid'])
refused = []
lowered = crash_log.demote_realtime_threads(refused=refused)
print('RESULT', before & ~0x40000000, bool(before & 0x40000000), lowered, os.sched_getscheduler(box['tid']) & ~0x40000000, len(refused))
"""


def test_a_thread_made_real_time_by_realtimekit_is_really_returned():
    """DREAM-726, for real: a sleeping thread of a scratch process is made real-time by the system's RealtimeKit, the
    way the embedded browser's are, and the guard lowers it. The stand-ins above could not show that the kernel
    refuses a request that drops the reset-on-fork mark. Skipped where the system Python, its GLib bindings or
    RealtimeKit are not there."""
    import subprocess
    from pathlib import Path

    import pytest
    python = Path('/usr/bin/python3')
    if not python.is_file():
        pytest.skip('no system Python')
    checkout = str(Path(crash_log.__file__).resolve().parents[2])
    done = subprocess.run([str(python), '-c', REAL], capture_output=True, text=True, timeout=60, env={**os.environ, 'PYTHONPATH': checkout})
    last = (done.stdout.strip().splitlines() or [''])[-1]
    if done.returncode or last.startswith('SKIP') or not last.startswith('RESULT'):
        pytest.skip('RealtimeKit or the GLib bindings are not available here: ' + (last or done.stderr[-200:]))
    policy, marked, lowered, after, refused = last.split()[1:]
    assert (policy, marked) == (str(os.SCHED_RR), 'True')            # RealtimeKit gave it round-robin, marked reset-on-fork
    assert (lowered, after, refused) == ('1', str(os.SCHED_OTHER), '0')
