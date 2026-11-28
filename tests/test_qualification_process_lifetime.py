"""Owned qualification children must not outlive a completed or interrupted gate."""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from test_qualification_managed_gates import qualifier as _qualifier, checkout as _checkout

qualifier = _qualifier
checkout = _checkout

CHILD = r'''
import json, os, signal, socket, sys, time
from pathlib import Path
root = Path(sys.argv[1])
if sys.argv[2] == 'stubborn':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
else:
    def stop(*_):
        (root / 'graceful').write_text('yes')
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
sock = socket.socket()
sock.bind(('127.0.0.1', 0))
sock.listen()
(root / 'ready').write_text(json.dumps({'pid': os.getpid(), 'port': sock.getsockname()[1]}))
deadline = time.monotonic() + 15
while time.monotonic() < deadline and not (root / 'stop').exists():
    (root / 'heartbeat').write_text(str(time.monotonic()))
    time.sleep(.02)
'''
PARENT = r'''
import subprocess, sys, time
from pathlib import Path
root = Path(sys.argv[1])
child = subprocess.Popen([sys.executable, '-c', sys.argv[2], str(root), sys.argv[3]])
deadline = time.monotonic() + 3
while not (root / 'ready').exists() and time.monotonic() < deadline:
    time.sleep(.01)
if not (root / 'ready').exists():
    raise SystemExit(9)
if sys.argv[4] == 'exit':
    raise SystemExit(0)
time.sleep(15)
'''


def port_open(port):
    with socket.socket() as sock:
        sock.settimeout(.1)
        return sock.connect_ex(('127.0.0.1', port)) == 0


def wait_until(predicate, seconds=3):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.01)
    assert predicate(), 'Owned synthetic fixture did not reach its expected state'


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process-group behavior')
@pytest.mark.parametrize('ending', ['timeout', 'exit', 'interrupt'])
@pytest.mark.parametrize('behavior', ['normal', 'stubborn'])
def test_owned_descendants_stop_and_parent_is_reaped(
        qualifier, tmp_path, monkeypatch, ending, behavior):
    process = qualifier._run_fixture_process
    owned = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        assert kwargs['start_new_session'] is True
        child = real_popen(*args, **kwargs)
        assert os.getpgid(child.pid) == child.pid != os.getpgrp()
        owned.append(child)
        return child

    monkeypatch.setattr(qualifier.subprocess, 'Popen', popen)
    if ending == 'interrupt':
        def interrupted_wait(*args, **kwargs):
            wait_until(lambda: (tmp_path / 'ready').exists())
            raise KeyboardInterrupt('synthetic interrupt')

        monkeypatch.setattr(qualifier, '_wait_fixture_process', interrupted_wait)
    argv = [sys.executable, '-c', PARENT, str(tmp_path), CHILD, behavior,
            'exit' if ending == 'exit' else 'wait']
    start = time.monotonic()
    try:
        kwargs = dict(cwd=tmp_path, env=dict(os.environ), timeout=.4,
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if ending == 'exit':
            assert process(argv, **kwargs).returncode == 0
        else:
            error = subprocess.TimeoutExpired if ending == 'timeout' else KeyboardInterrupt
            with pytest.raises(error):
                process(argv, **kwargs)
        assert time.monotonic() - start < 5
        child = json.loads((tmp_path / 'ready').read_text())
        wait_until(lambda: not port_open(child['port']), seconds=.5)
        heartbeat = (tmp_path / 'heartbeat').read_text()
        time.sleep(.08)
        assert (tmp_path / 'heartbeat').read_text() == heartbeat
        assert owned[0].returncode is not None
        with pytest.raises(ChildProcessError):
            os.waitpid(owned[0].pid, os.WNOHANG)
        if behavior == 'normal':
            assert (tmp_path / 'graceful').read_text() == 'yes'
    finally:
        (tmp_path / 'stop').touch()
        for child in owned:
            # Retain the same ownership fence in emergency test cleanup: a
            # reaped leader's numeric ID is no longer ours to signal.
            if child.returncode is None and child.pid != os.getpgrp():
                try:
                    if os.getpgid(child.pid) == child.pid:
                        os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if child.poll() is None:
                child.kill()
            child.wait(timeout=2)


@pytest.mark.parametrize('override', [None, 1, 23, 1800])
def test_effective_watchdogs_are_reported_per_gate(
        qualifier, checkout, tmp_path, monkeypatch, override):
    calls = {}

    def run(name, *, timeout):
        calls[name] = timeout
        return {'status': 'verified'}

    monkeypatch.setattr(qualifier, 'run_gate', run)
    output = tmp_path / 'report.json'
    argv = ['--gate', 'board_ui', '--gate', 'http', '--output', str(output)]
    if override is not None:
        argv += ['--timeout', str(override)]
    assert qualifier.main(argv) == 0
    expected = {'board_ui': override or 360, 'http': override or 180}
    assert calls == expected
    report = json.loads(output.read_text())
    assert report['fixture_watchdog_seconds_by_gate'] == expected
    assert 'fixture_watchdog_seconds' not in report


@pytest.mark.parametrize('timeout', ['0', '-1', '1801'])
def test_invalid_watchdog_never_starts_a_process(qualifier, monkeypatch, timeout):
    monkeypatch.setattr(qualifier, 'run_gate', lambda *a, **k: pytest.fail('must not execute'))
    with pytest.raises(SystemExit) as caught:
        qualifier.main(['--timeout', timeout])
    assert caught.value.code == 2


def test_nonzero_exit_retains_code_without_capturing_output(qualifier, tmp_path, capfd):
    marker = 'PRIVATE_SYNTHETIC_STDOUT_STDERR'
    result = qualifier._run_fixture_process(
        [sys.executable, '-c', f'import sys; print({marker!r}); print({marker!r}, file=sys.stderr); sys.exit(7)'],
        cwd=tmp_path, env=dict(os.environ), timeout=3,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert result.returncode == 7
    assert result.stdout is None and result.stderr is None
    captured = capfd.readouterr()
    assert marker not in captured.out + captured.err


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process-group behavior')
def test_cleanup_does_not_signal_unrelated_fixture(qualifier, tmp_path):
    sentinel = subprocess.Popen([sys.executable, '-c', CHILD, str(tmp_path), 'normal'],
                                start_new_session=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_until(lambda: (tmp_path / 'ready').exists())
        port = json.loads((tmp_path / 'ready').read_text())['port']
        result = qualifier._run_fixture_process(
            [sys.executable, '-c', 'pass'], cwd=tmp_path, env=dict(os.environ), timeout=3,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert result.returncode == 0
        assert sentinel.poll() is None and port_open(port)
    finally:
        (tmp_path / 'stop').touch()
        try:
            sentinel.wait(timeout=2)
        except subprocess.TimeoutExpired:
            sentinel.kill()
            sentinel.wait(timeout=2)


@pytest.mark.parametrize('primary', [subprocess.TimeoutExpired('fixture', .1),
                                    KeyboardInterrupt('interrupt'), SystemExit(4)])
def test_cleanup_failure_preserves_primary_exception(qualifier, monkeypatch, primary):
    calls = []

    def wait(*args, **kwargs):
        raise primary

    monkeypatch.setattr(qualifier.subprocess, 'Popen', lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(qualifier, '_wait_fixture_process', wait)

    def fail_cleanup(*args, **kwargs):
        calls.append('cleanup')
        raise OSError('PRIVATE_CLEANUP_PATH')

    monkeypatch.setattr(qualifier, '_stop_fixture_process', fail_cleanup)
    with pytest.raises(type(primary)) as caught:
        qualifier._run_fixture_process(['fixture'], cwd='.', env={}, timeout=.1,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert caught.value is primary
    assert caught.value.fixture_cleanup_failed is True
    assert calls == ['cleanup']
    assert 'PRIVATE_CLEANUP_PATH' not in str(caught.value.__notes__)


@pytest.mark.parametrize('returncode', [0, 7])
def test_parent_exit_with_cleanup_failure_is_not_verified(qualifier, monkeypatch, returncode):
    def popen(argv, **kw):
        report = Path(next(arg.split('=', 1)[1] for arg in argv if arg.startswith('--junitxml=')))
        report.write_text('<testsuite tests="1"><testcase name="fixture"/></testsuite>')
        return SimpleNamespace(wait=lambda **kw: returncode)

    monkeypatch.setattr(qualifier.subprocess, 'Popen', popen)
    monkeypatch.setattr(qualifier, '_wait_fixture_process', lambda *a, **kw: returncode)

    def fail_cleanup(*a, **kw):
        raise OSError('PRIVATE_CLEANUP_PATH')

    monkeypatch.setattr(qualifier, '_stop_fixture_process', fail_cleanup)
    result = qualifier.run_gate('http', timeout=1)
    assert result['status'] == 'failed' and result['cleanup_status'] == 'failed'
    assert result['exit_code'] == returncode and result['tests'] == 1
    if returncode:
        assert result['reason'] == 'Fixture command returned a nonzero exit code.'
    else:
        assert result['reason'] == result['cleanup_reason']
    assert 'could not start' not in result['reason']
    assert 'PRIVATE_CLEANUP_PATH' not in json.dumps(result)


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process-group behavior')
def test_failed_term_and_reap_still_attempt_force_with_bounded_wait(qualifier, monkeypatch):
    calls = []
    first = OSError('synthetic permission error')

    def killpg(pid, sig):
        assert pid == 12345
        calls.append(sig)
        if sig == signal.SIGTERM:
            raise first

    def wait(*, timeout):
        calls.append(('reap', timeout))
        raise subprocess.TimeoutExpired('fixture', timeout)

    monkeypatch.setattr(qualifier.os, 'killpg', killpg, raising=False)
    monkeypatch.setattr(qualifier, '_observe_fixture_process', lambda *a: None)
    process = SimpleNamespace(pid=12345, wait=wait)
    with pytest.raises(OSError) as caught:
        qualifier._stop_fixture_process(process, process_group=True)
    assert caught.value is first
    assert calls == [signal.SIGTERM, signal.SIGKILL, ('reap', 1.0)]


def test_timeout_with_cleanup_failure_stays_a_timeout(qualifier, monkeypatch):
    def wait(*a, **kw):
        raise subprocess.TimeoutExpired('fixture', .1)

    monkeypatch.setattr(qualifier.subprocess, 'Popen', lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(qualifier, '_wait_fixture_process', wait)

    def fail_cleanup(*a, **kw):
        raise OSError('PRIVATE_CLEANUP_PATH')

    monkeypatch.setattr(qualifier, '_stop_fixture_process', fail_cleanup)
    result = qualifier.run_gate('http', timeout=.1)
    assert result['status'] == 'failed' and result['timed_out'] is True
    assert result['cleanup_status'] == 'failed'
    assert 'PRIVATE_CLEANUP_PATH' not in json.dumps(result)


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process-group behavior')
def test_interrupted_grace_still_forces_and_reaps_owned_group(qualifier, monkeypatch):
    calls = []
    interruption = KeyboardInterrupt('synthetic interrupt')

    def killpg(pid, sig):
        assert pid == 12345
        calls.append(sig)
        if sig == signal.SIGTERM:
            raise interruption

    monkeypatch.setattr(qualifier.os, 'killpg', killpg)
    monkeypatch.setattr(qualifier, '_observe_fixture_process', lambda *a: None)
    process = SimpleNamespace(pid=12345, wait=lambda **kw: calls.append(('reap', kw['timeout'])))
    with pytest.raises(KeyboardInterrupt) as caught:
        qualifier._stop_fixture_process(process, process_group=True)
    assert caught.value is interruption
    assert calls == [signal.SIGTERM, signal.SIGKILL, ('reap', 1.0)]


def test_direct_child_platform_has_bounded_cleanup_and_explicit_limit(
        qualifier, checkout, tmp_path, monkeypatch):
    monkeypatch.setattr(qualifier, 'PROCESS_GROUPS', False)
    monkeypatch.setattr(qualifier, '_TERMINATE_GRACE_SECONDS', .01)
    monkeypatch.setattr(qualifier.os, 'killpg', lambda *a: pytest.fail('must not signal groups'), raising=False)
    calls = []
    process = SimpleNamespace(returncode=None, poll=lambda: None)
    process.terminate = lambda: calls.append('terminate')
    process.kill = lambda: calls.append('kill')
    process.wait = lambda **kw: calls.append(('reap', kw['timeout']))
    qualifier._stop_fixture_process(process, process_group=False)
    assert calls == ['terminate', 'kill', ('reap', 1.0)]
    monkeypatch.setattr(qualifier, 'run_gate', lambda *a, **k: {'status': 'verified'})
    output = tmp_path / 'report.json'
    assert qualifier.main(['--gate', 'http', '--output', str(output)]) == 0
    report = json.loads(output.read_text())
    assert report['schema_version'] == 2
    assert report['fixture_process_cleanup']['scope'] == 'direct_child_only'
    assert 'Descendant cleanup is unavailable' in report['fixture_process_cleanup']['limits']


@pytest.mark.skipif(not hasattr(os, 'WNOWAIT'), reason='Non-reaping POSIX wait required')
@pytest.mark.parametrize('ending', ['exit', 'timeout'])
def test_group_id_is_reserved_until_last_signal(qualifier, monkeypatch, ending):
    events = []
    state = {'reaped': False}

    def reap(**kwargs):
        state['reaped'] = True
        events.append('reap')
        return 0

    def observe(kind, pid, flags):
        assert flags & os.WNOWAIT
        assert not state['reaped']
        events.append('observe')
        if ending == 'timeout':
            return None
        return SimpleNamespace(si_pid=pid, si_code=os.CLD_EXITED, si_status=0)

    def signal_group(pid, sig):
        # A reused numeric group would now belong to unrelated work.
        assert not state['reaped'], 'Signal would reach a reused process-group ID'
        events.append(('signal', sig))

    monkeypatch.setattr(qualifier.os, 'waitid', observe)
    monkeypatch.setattr(qualifier.os, 'killpg', signal_group)
    monkeypatch.setattr(qualifier, '_TERMINATE_GRACE_SECONDS', 0)
    process = SimpleNamespace(pid=12345, args=['fixture'], wait=reap, poll=reap, returncode=None)
    monkeypatch.setattr(qualifier.subprocess, 'Popen', lambda *a, **k: process)
    if ending == 'timeout':
        with pytest.raises(subprocess.TimeoutExpired):
            qualifier._run_fixture_process(['fixture'], cwd='.', env={}, timeout=0,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        assert qualifier._run_fixture_process(
            ['fixture'], cwd='.', env={}, timeout=1,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    assert events[-1] == 'reap'
    assert ('signal', signal.SIGTERM) in events and ('signal', signal.SIGKILL) in events


@pytest.mark.skipif(not hasattr(os, 'WNOWAIT'), reason='Non-reaping POSIX wait required')
def test_group_absence_prevents_later_escalation(qualifier, monkeypatch):
    calls = []

    def signal_group(pid, sig):
        calls.append(sig)
        if sig == signal.SIGTERM:
            raise ProcessLookupError
        pytest.fail('Must never target a numeric group after confirming it absent')

    monkeypatch.setattr(qualifier.os, 'killpg', signal_group)
    monkeypatch.setattr(qualifier.os, 'waitid', lambda *a: None)
    process = SimpleNamespace(pid=12345, returncode=None, poll=lambda: None,
                              wait=lambda **kw: calls.append('reap'))
    qualifier._stop_fixture_process(process, process_group=True)
    assert calls == [signal.SIGTERM, 'reap']


@pytest.mark.skipif(not hasattr(os, 'WNOWAIT'), reason='Non-reaping POSIX wait required')
@pytest.mark.parametrize('lost', ['known_reaped', 'external_reaper'])
def test_lost_leader_ownership_refuses_all_group_signals(qualifier, monkeypatch, lost):
    def no_child(*args):
        raise ChildProcessError('child already reaped elsewhere')

    monkeypatch.setattr(qualifier.os, 'waitid', no_child)
    monkeypatch.setattr(qualifier.os, 'killpg', lambda *a: pytest.fail('unknown group ownership'))
    process = SimpleNamespace(pid=12345, returncode=0 if lost == 'known_reaped' else None)
    with pytest.raises(ChildProcessError):
        qualifier._stop_fixture_process(process, process_group=True)


@pytest.mark.skipif(not hasattr(signal, 'SIGCHLD'), reason='POSIX signal handling required')
@pytest.mark.parametrize('handler', [signal.SIG_IGN, lambda *a: None])
def test_custom_child_reaper_refuses_launch_without_trustworthy_exit_status(qualifier, monkeypatch, handler):
    monkeypatch.setattr(qualifier.signal, 'getsignal', lambda *a: handler)
    monkeypatch.setattr(qualifier.subprocess, 'Popen', lambda *a, **kw: pytest.fail('cannot trust child exit status'))
    result = qualifier.run_gate('http', timeout=1)
    assert result['status'] == 'unavailable'
    assert 'default SIGCHLD handling' in result['reason']


def test_lost_child_after_launch_is_a_failed_run_not_a_launch_failure(qualifier, monkeypatch):
    monkeypatch.setattr(qualifier.subprocess, 'Popen', lambda *a, **k: SimpleNamespace())

    def lost(*args, **kwargs):
        raise ChildProcessError('PRIVATE_CHILD_DIAGNOSTIC')

    monkeypatch.setattr(qualifier, '_wait_fixture_process', lost)
    monkeypatch.setattr(qualifier, '_stop_fixture_process', lost)
    result = qualifier.run_gate('http', timeout=1)
    assert result['status'] == 'failed'
    assert result['cleanup_status'] == 'failed'
    assert 'could not start' not in result['reason']
    assert 'PRIVATE_CHILD_DIAGNOSTIC' not in json.dumps(result)


def test_failed_launch_is_unavailable_and_does_not_signal(qualifier, monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError('PRIVATE_INTERPRETER_PATH')

    monkeypatch.setattr(qualifier.subprocess, 'Popen', missing)
    monkeypatch.setattr(qualifier, '_stop_fixture_process', lambda *a, **k: pytest.fail('no process was created'))
    result = qualifier.run_gate('http', timeout=1)
    assert result['status'] == 'unavailable'
    assert result['reason'] == 'Fixture interpreter could not start.'
    assert 'PRIVATE_INTERPRETER_PATH' not in json.dumps(result)


@pytest.mark.skipif(os.name != 'posix', reason='POSIX child-reaping behavior')
def test_ignored_sigchld_in_private_process_cannot_launch_or_qualify_child(qualifier, tmp_path):
    code = r'''
import importlib.util, signal, subprocess, sys
spec = importlib.util.spec_from_file_location('fixture_qualifier', sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
signal.signal(signal.SIGCHLD, signal.SIG_IGN)
try:
    module._run_fixture_process(
        [sys.executable, '-c', 'from pathlib import Path; import sys; Path(sys.argv[1]).touch(); sys.exit(7)', sys.argv[2]],
        cwd='.', env={}, timeout=1, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
except module._FixtureWaitPolicyError:
    raise SystemExit(0)
raise SystemExit(9)
'''
    marker = tmp_path / 'child-launched'
    result = subprocess.run([sys.executable, '-c', code, str(qualifier.ROOT / 'scripts/qualify_production.py'),
                             str(marker)], cwd=tmp_path, timeout=5,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    assert result.returncode == 0
    assert not marker.exists()
