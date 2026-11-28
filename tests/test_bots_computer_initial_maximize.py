"""Initial fitting is bounded and belongs only to the browser just launched."""
import importlib.util
import errno
import os
from pathlib import Path
import subprocess
import sys
import types

import pytest

NORMAL = '_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_NORMAL'


@pytest.fixture
def fitter(monkeypatch):
    path = Path(__file__).parents[1] / 'dream/bots/computer_image/maximize-browser.py'
    spec = importlib.util.spec_from_file_location('initial_fit', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    state = {'time': 0, 'requests': [], 'windows': [], 'ticks': 0}
    state['actual_run'] = module.run
    processes = {100: (1, 'initial'), 101: (100, 'child'), 200: (1, 'other-launch')}
    monkeypatch.setattr(module, 'process', processes.get)
    monkeypatch.setattr(module.time, 'monotonic', lambda: state['time'])
    def sleep(seconds):
        state['time'] += seconds
        state['ticks'] += 1
        if callback := state.get('on_tick'):
            callback()
    monkeypatch.setattr(module.time, 'sleep', sleep)
    def run(*argv):
        if argv[0] == 'wmctrl':
            state['requests'].append(argv)
            if state.get('fail_window') == argv[2]:
                return None
            return ''
        if argv[:2] == ('xdotool', 'search'):
            return '\n'.join(w['id'] for w in state['windows'])
        if argv[:2] == ('xprop', '-root'):
            return ', '.join(hex(int(w['id'])) for w in state['windows'] if w.get('managed', True))
        wid = argv[2]
        window = next(w for w in state['windows'] if w['id'] == wid)
        if argv[0] == 'xdotool':
            return str(window['pid'])
        return window.get('kind', NORMAL + '\nWM_WINDOW_ROLE(STRING) = "browser"')
    monkeypatch.setattr(module, 'run', run)
    return module, state, processes


@pytest.mark.parametrize('code,expected', [(0, ''), (1, None)])
def test_empty_success_and_failed_command_are_distinct(fitter, monkeypatch, code, expected):
    module, state, _ = fitter
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess(a, code, '', ''))
    assert state['actual_run']('wmctrl', '-ir', '1') == expected


def test_only_new_owned_managed_normal_windows_are_fitted_once(fitter):
    module, state, _ = fitter
    state['windows'] = [
        {'id': '1', 'pid': 101},  # Existing: never resized.
        {'id': '2', 'pid': 200},  # Concurrent independent launch.
        {'id': '3', 'pid': 101, 'kind': '_NET_WM_WINDOW_TYPE_DIALOG'},
        {'id': '4', 'pid': 101, 'managed': False},
        {'id': '5', 'pid': 101},
        # DREAM-732: a pop-up restored with the session, and a window with no role.
        {'id': '6', 'pid': 101, 'kind': NORMAL + '\nWM_WINDOW_ROLE(STRING) = "pop-up"'},
        {'id': '7', 'pid': 101, 'kind': NORMAL + '\nWM_WINDOW_ROLE:  not found.'},
    ]
    module.maximize(100, 'browser', {'1'})
    assert state['requests'] == [('wmctrl', '-ir', '5', '-b', 'add,maximized_vert,maximized_horz')]
    assert state['ticks'] == 0  # No watchdog after a request; resizing remains free.


def test_late_mapping_then_reopened_window(fitter):
    module, state, _ = fitter
    state['windows'] = [{'id': '7', 'pid': 101, 'managed': False}]
    state['on_tick'] = lambda: state['windows'][0].update(managed=state['ticks'] >= 3)
    module.maximize(100, 'browser', set())
    assert state['ticks'] == 3 and len(state['requests']) == 1
    state['windows'] = [{'id': '8', 'pid': 101}]
    module.maximize(100, 'browser', {'7'})
    assert [request[2] for request in state['requests']] == ['7', '8']


def test_existing_window_does_not_hold_helper_forever(fitter):
    module, state, _ = fitter
    state['windows'] = [{'id': '1', 'pid': 101}]
    module.maximize(100, 'browser', {'1'}, seconds=.3)
    assert state['requests'] == []
    assert .3 <= state['time'] < .5


def test_failed_request_retries_without_touching_successful_windows(fitter):
    module, state, _ = fitter
    state['windows'] = [{'id': '1', 'pid': 101}, {'id': '2', 'pid': 101}]
    state['fail_window'] = '2'
    state['on_tick'] = lambda: state.update(fail_window=None)
    module.maximize(100, 'browser', set())
    assert [request[2] for request in state['requests']] == ['1', '2', '2']
    assert state['ticks'] == 1


def test_permanent_wm_request_failure_expires(fitter):
    module, state, _ = fitter
    state['windows'] = [{'id': '1', 'pid': 101}]
    state['fail_window'] = '1'
    module.maximize(100, 'browser', set(), seconds=.3)
    assert len(state['requests']) == 3
    assert .3 <= state['time'] < .5


def test_forwarded_launch_cannot_claim_other_browser_process_windows(fitter):
    module, state, processes = fitter
    state['windows'] = [{'id': '1', 'pid': 200}, {'id': '2', 'pid': 200}]
    # The first window existed at launch. The second may be a forwarded request
    # or concurrent user activity: neither is owned by the new launcher.
    state['on_tick'] = lambda: processes.pop(100)
    module.maximize(100, 'browser', {'1'})
    assert state['requests'] == [] and state['ticks'] == 1


@pytest.mark.parametrize('replacement', [None, (1, 'reused-pid')])
def test_exited_or_replaced_launcher_cannot_resize_windows(fitter, replacement):
    module, state, processes = fitter
    def change():
        processes[100] = replacement
        state['windows'] = [{'id': '9', 'pid': 101}]
    state['on_tick'] = change
    module.maximize(100, 'browser', set())
    assert state['requests'] == [] and state['ticks'] == 1


@pytest.fixture
def existing_browser(fitter, monkeypatch):
    module, state, processes = fitter
    state['calls'] = []
    state['closed'] = False
    state['responses'] = {
        'SystemInfo.getProcessInfo': {'processInfo': [{'type': 'browser', 'id': 100}]},
        'Target.createTarget': {'targetId': 'new-target'},
        'Browser.getWindowForTarget': {'windowId': 42},
        'Browser.setWindowBounds': {},
    }
    class Client:
        def __init__(self, url):
            pass
        def connect(self):
            state['connected'] = True
        def close(self):
            state['closed'] = True
        def call(self, method, params, **kwargs):
            state['calls'].append((method, params))
            result = state['responses'][method]
            if isinstance(result, Exception):
                raise result
            return result
    monkeypatch.setitem(sys.modules, 'page_browser', types.SimpleNamespace(
        CdpClient=Client, discover_ws_url=lambda port: 'ws://127.0.0.1:9222/fixture'))
    monkeypatch.setattr(module, 'profile_process', lambda profile: (100, (1, 'initial')))
    return module, state, processes


@pytest.mark.parametrize('landing', ['brave://newtab/', 'chrome://newtab/', 'about:blank'])
def test_existing_profile_launch_fits_only_exact_created_window(existing_browser, landing):
    module, state, _ = existing_browser
    assert module.open_existing('/private-profile', landing)
    assert state['calls'] == [
        ('SystemInfo.getProcessInfo', {}),
        ('Target.createTarget', {'url': landing, 'newWindow': True}),
        ('Browser.getWindowForTarget', {'targetId': 'new-target'}),
        ('Browser.setWindowBounds', {'windowId': 42, 'bounds': {'windowState': 'maximized'}}),
    ]
    assert state['closed']
    assert not state['requests']  # No scanning/resizing of concurrent WM windows.


@pytest.mark.parametrize('failure', ['wrong-endpoint', 'reused-pid', 'lost-create-reply', 'bad-target', 'bad-window'])
def test_existing_profile_failure_never_replays_or_guesses_window(existing_browser, failure):
    module, state, processes = existing_browser
    if failure == 'wrong-endpoint':
        state['responses']['SystemInfo.getProcessInfo'] = {'processInfo': [{'type': 'browser', 'id': 200}]}
    elif failure == 'reused-pid':
        processes[100] = (1, 'replaced')
    elif failure == 'lost-create-reply':
        state['responses']['Target.createTarget'] = OSError('Lost reply')
    elif failure == 'bad-target':
        state['responses']['Target.createTarget'] = {'targetId': None}
    else:
        state['responses']['Browser.getWindowForTarget'] = {'windowId': '42'}
    with pytest.raises((RuntimeError, OSError)):
        module.open_existing('/private-profile', 'about:blank')
    methods = [call[0] for call in state['calls']]
    assert methods.count('Target.createTarget') <= 1
    assert 'Browser.setWindowBounds' not in methods
    if failure in {'wrong-endpoint', 'reused-pid'}:
        assert 'Target.createTarget' not in methods
    assert state['closed']


def test_absent_or_stale_profile_permits_fresh_launch_without_cdp(existing_browser, monkeypatch):
    module, state, _ = existing_browser
    monkeypatch.setattr(module, 'profile_process', lambda profile: None)
    assert not module.open_existing('/absent-profile', 'about:blank')
    assert not state['calls'] and not state.get('connected')


def test_arbitrary_launch_url_rejected_before_cdp(existing_browser):
    module, state, _ = existing_browser
    with pytest.raises(ValueError):
        module.open_existing('/private-profile', 'https://example.test')
    assert not state['calls']


@pytest.mark.parametrize('case', ['matching', 'other-profile', 'profile-prefix', 'other-port', 'stale', 'malformed-lock'])
@pytest.mark.parametrize('process_title', [False, True])
def test_singleton_requires_live_matching_profile_and_debug_port(fitter, monkeypatch, tmp_path, case, process_title):
    module, _, processes = fitter
    profile = tmp_path / 'profile with spaces'
    profile.mkdir()
    (profile / 'SingletonLock').symlink_to('host-100' if case != 'malformed-lock' else 'invalid')
    command = tmp_path / 'cmdline'
    arg_profile = str(profile) if case != 'other-profile' else '/different-profile'
    if case == 'profile-prefix':
        arg_profile += ' sibling'
    port = '9222' if case != 'other-port' else '9000'
    command.write_bytes(b'brave\0' + ('--user-data-dir=' + arg_profile).encode() + b'\0' +
                        ('--remote-debugging-port=' + port).encode() + b'\0')
    if process_title:
        command.write_bytes(command.read_bytes().rstrip(b'\0').replace(b'\0', b' ') + b'\0')
    monkeypatch.setattr(module, 'Path', lambda path: command if str(path) == '/proc/100/cmdline' else Path(path))
    if case == 'stale':
        processes.pop(100)
    assert module.profile_process(profile) == ((100, (1, 'initial')) if case == 'matching' else None)


@pytest.mark.parametrize('status,launches', [(0, False), (3, True), (1, False), (64, False)])
@pytest.mark.parametrize('protected', [False, True])
def test_launcher_only_falls_back_for_absent_profile(tmp_path, status, launches, protected):
    home = tmp_path / 'home'
    profile = home / ('.protected-browser-profile' if protected else '.brave-profile')
    profile.mkdir(parents=True)
    (profile / 'SingletonLock').symlink_to('fixture-100')
    binaries = tmp_path / 'bin'
    binaries.mkdir()
    marker = tmp_path / 'browser-launched'
    configured = tmp_path / 'profile-configured'
    for name, source in {
        'python3': ('import sys, os\nfrom pathlib import Path\n'
                    'if "--serialize" in sys.argv: os.execv("/bin/bash", ["/bin/bash", sys.argv[3], "--serialized"])\n'
                    'if "configure-profile" in sys.argv: Path(' + repr(str(configured)) + ').touch()\n'
                    'sys.exit(' + str(status) + ' if "--existing" in sys.argv else 0)\n'),
        'brave-browser': 'from pathlib import Path\nPath(' + repr(str(marker)) + ').touch()\n',
    }.items():
        binary = binaries / name
        binary.write_text('#!' + sys.executable + '\n' + source)
        binary.chmod(0o700)
    script = Path(__file__).parents[1] / 'dream/bots/computer_image/launch-browser.sh'
    result = subprocess.run(['/bin/bash', str(script)], env={'HOME': str(home), 'PATH': str(binaries),
                            'DREAM_COMPUTER_PROTECTED': '1' if protected else '0'},
                            capture_output=True, text=True, timeout=3)
    assert result.returncode == (0 if status in {0, 3} else status)
    assert marker.exists() is launches
    assert configured.exists() is (protected and status == 3)


def test_launch_lock_wait_is_bounded(fitter, monkeypatch):
    module, state, _ = fitter
    def busy(*args):
        raise BlockingIOError(errno.EAGAIN, 'busy')
    monkeypatch.setattr(module.fcntl, 'flock', busy)
    with pytest.raises(TimeoutError):
        module.lock_launch(9, seconds=.3)
    assert .3 <= state['time'] < .5


@pytest.mark.parametrize('kind', ['fifo', 'symlink', 'directory', 'hardlink'])
def test_unsafe_launch_lock_fails_without_blocking_or_truncating(tmp_path, kind):
    lock = tmp_path / '.dream-browser-launch.lock'
    sentinel = tmp_path / 'sentinel'
    sentinel.write_text('preserve')
    if kind == 'fifo':
        os.mkfifo(lock)
    elif kind == 'symlink':
        lock.symlink_to(sentinel)
    elif kind == 'hardlink':
        lock.hardlink_to(sentinel)
    else:
        lock.mkdir()
    helper = Path(__file__).parents[1] / 'dream/bots/computer_image/maximize-browser.py'
    result = subprocess.run([sys.executable, str(helper), '--serialize', '/unused', str(tmp_path / 'profile')],
                            env={**os.environ, 'HOME': str(tmp_path)}, capture_output=True, timeout=2)
    assert result.returncode == 1
    assert sentinel.read_text() == 'preserve'


@pytest.mark.parametrize('pending', ['live', 'stale', 'reused-pid'])
def test_pending_cold_launch_checks_owner_start_identity(tmp_path, pending):
    lock = tmp_path / '.dream-browser-launch.lock'
    start = Path(f'/proc/{os.getpid()}/stat').read_text().rsplit(')', 1)[1].split()[19]
    pid = os.getpid() if pending != 'stale' else 999999999
    lock.write_text(f'{pid} {start if pending != "reused-pid" else "old-start"}\n')
    script = tmp_path / 'launch-browser.sh'
    marker = tmp_path / 'launched'
    script.write_text('printf yes > "' + str(marker) + '"\n')
    helper = Path(__file__).parents[1] / 'dream/bots/computer_image/maximize-browser.py'
    result = subprocess.run([sys.executable, str(helper), '--serialize', str(script), str(tmp_path / 'profile')],
                            env={**os.environ, 'HOME': str(tmp_path)}, capture_output=True, timeout=2)
    assert result.returncode == (1 if pending == 'live' else 0)
    assert marker.exists() is (pending != 'live')


def test_ready_gate_is_read_only_and_matches_browser_identity(existing_browser):
    module, state, _ = existing_browser
    assert module.wait_ready('/profile', 100, (1, 'initial'), seconds=.3)
    assert state['calls'] == [('SystemInfo.getProcessInfo', {})]
    assert state['closed']
