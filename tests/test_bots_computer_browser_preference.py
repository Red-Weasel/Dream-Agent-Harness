"""Browser focus keeps process/type checks for the default Brave image."""
import json
import sys
import subprocess
from pathlib import Path

import pytest

class Request:
    async def json(self):
        return {'app': 'browser'}


@pytest.fixture
def gateway():
    pytest.importorskip('aiohttp', reason='Gateway dependency is installed in the computer image')
    from dream.bots.computer_image import gateway as module
    return module


@pytest.fixture
def desktop(monkeypatch, tmp_path, gateway):
    calls = []
    processes = {'101': b'brave', '102': b'python3', '103': b'brave'}
    for pid, name in processes.items():
        folder = tmp_path / pid
        folder.mkdir()
        (folder / 'comm').write_bytes(name)

    async def check(_data):
        pass

    async def run(argv, **kwargs):
        calls.append(argv)
        if argv[1] == 'search':
            output = b'11\n12\n13\n'
        elif argv[0] == 'xprop':
            output = (b'_NET_WM_WINDOW_TYPE_UTILITY' if argv[2] == '13'
                      else b'_NET_WM_WINDOW_TYPE_NORMAL')
        elif argv[1] == 'getwindowpid':
            output = {'11': b'101', '12': b'102', '13': b'103'}[argv[2]]
        elif argv[1] == 'get_desktop_for_window':
            output = b'2'
        elif argv[1] == 'getactivewindow':
            output = b'11'
        else:
            output = b''
        return {'code': 0, 'stdout': output, 'stderr': b''}

    async def no_launch(request, argv):
        pass

    monkeypatch.setattr(gateway, 'launch_desktop_process', no_launch)
    monkeypatch.setattr(gateway, 'check_mutation', check)
    monkeypatch.setattr(gateway, 'run', run)
    monkeypatch.setattr(gateway, 'Path', lambda root, pid, leaf: tmp_path / pid / leaf)
    return calls, tmp_path


async def test_brave_focus_rejects_utility_and_spoofed_windows(desktop, monkeypatch, gateway):
    calls, _ = desktop
    monkeypatch.setenv('DREAM_COMPUTER_BROWSER', 'brave')
    response = await gateway.launch(Request())
    assert json.loads(response.body) == {'launched': True}
    assert calls[0] == ['xdotool', 'search', '--class', '^[Bb]rave-browser$']
    assert ['xdotool', 'set_desktop', '2', 'windowmap', '11', 'windowraise', '11',
            'windowactivate', '--sync', '11'] in calls
    assert not any(call[1] == 'getwindowpid' and call[2] == '13' for call in calls)


async def test_explicit_chromium_focus_still_requires_chromium_process(desktop, monkeypatch, gateway):
    calls, proc = desktop
    monkeypatch.setenv('DREAM_COMPUTER_BROWSER', 'chromium')
    with pytest.raises(OSError, match='No normal browser window'):
        await gateway.launch(Request())
    assert not any('windowactivate' in call for call in calls)
    (proc / '101' / 'comm').write_bytes(b'chromium')
    response = await gateway.launch(Request())
    assert json.loads(response.body)['launched']
    assert calls[0][-1] == '^chromium$'


async def test_browser_config_cannot_be_an_arbitrary_command(desktop, monkeypatch, gateway):
    calls, _ = desktop
    monkeypatch.setenv('DREAM_COMPUTER_BROWSER', 'brave; touch /tmp/not-allowed')
    with pytest.raises(gateway.Invalid, match='Unsupported computer browser'):
        await gateway.launch(Request())
    assert not calls


def test_startup_rejects_unsupported_browser_before_desktop_or_profile_access(tmp_path):
    # Execute the actual entrypoint; failure must occur before it starts services.
    script = Path(__file__).parents[1] / 'dream/bots/computer_image/start.sh'
    result = subprocess.run(['/bin/bash', str(script)], env={
        'DREAM_COMPUTER_BROWSER': 'firefox', 'PATH': str(tmp_path)},
        capture_output=True, text=True, timeout=3)
    assert result.returncode == 64
    assert result.stderr == 'Unsupported computer browser\n'


async def test_default_browser_is_brave(desktop, monkeypatch, gateway):
    calls, _ = desktop
    monkeypatch.delenv('DREAM_COMPUTER_BROWSER', raising=False)
    response = await gateway.launch(Request())
    assert json.loads(response.body)['launched']
    assert calls[0][-1] == '^[Bb]rave-browser$'


@pytest.mark.parametrize('remaining_windows', [b'', b'13\n'])
async def test_closed_browser_relaunches_then_validates_focus(desktop, monkeypatch, gateway, remaining_windows):
    calls, _ = desktop
    monkeypatch.delenv('DREAM_COMPUTER_BROWSER', raising=False)
    original = gateway.run
    searches = 0
    launches = []

    async def run(argv, **kwargs):
        nonlocal searches
        if argv[1] == 'search':
            searches += 1
            if searches == 1:
                return {'code': 0 if remaining_windows else 1, 'stdout': remaining_windows, 'stderr': b''}
        return await original(argv, **kwargs)

    async def launch(request, argv):
        launches.append(argv)

    monkeypatch.setattr(gateway, 'run', run)
    monkeypatch.setattr(gateway, 'launch_desktop_process', launch)
    response = await gateway.launch(Request())
    assert json.loads(response.body)['launched']
    assert launches == [['/opt/dream-computer/launch-browser.sh']]
    assert any('windowactivate' in call for call in calls)


@pytest.mark.parametrize(('selection', 'binary', 'profile', 'landing'), [
    (None, 'brave-browser', '.brave-profile', 'brave://newtab/'),
    ('brave', 'brave-browser', '.brave-profile', 'brave://newtab/'),
    ('chromium', 'chromium', '.browser-profile', 'chrome://newtab/'),
])
def test_shared_browser_launcher_opens_new_tab_in_normal_maximized_window(
        tmp_path, selection, binary, profile, landing):
    # Run the real shell entrypoint against an argv recorder, with no browser/X.
    binaries = tmp_path / 'bin'
    binaries.mkdir()
    home = tmp_path / 'home with spaces $(not-a-command)'
    preferences = home / profile / 'Default' / 'Preferences'
    preferences.parent.mkdir(parents=True)
    saved_preferences = '{"session":{"restore_on_startup":1},"custom":"keep"}'
    preferences.write_text(saved_preferences)
    capture = tmp_path / 'argv.json'
    fake = binaries / binary
    fake.write_text(f'#!{sys.executable}\n' +
                    'import json, os, sys\n' +
                    'with open(os.environ["ARGV_CAPTURE"], "w") as stream:\n' +
                    '    json.dump(sys.argv[1:], stream)\n')
    fake.chmod(0o700)
    helper = binaries / 'python3'
    helper.write_text('#!/bin/sh\nif [ "$2" = --serialize ]; then exec /bin/bash "$3" --serialized; fi\nexit 0\n')
    helper.chmod(0o700)
    env = {'HOME': str(home), 'PATH': str(binaries), 'ARGV_CAPTURE': str(capture)}
    if selection is not None:
        env['DREAM_COMPUTER_BROWSER'] = selection
    script = Path(__file__).parents[1] / 'dream/bots/computer_image/launch-browser.sh'
    # Both initial startup and reopening use this same script and persistent profile.
    for _ in range(2):
        result = subprocess.run(['/bin/bash', str(script)], env=env,
                                capture_output=True, text=True, timeout=3)
        assert result.returncode == 0, result.stderr
        argv = json.loads(capture.read_text())
        assert argv[-1] == landing
        assert 'about:blank' not in argv
        assert '--start-maximized' in argv
        assert '--window-position=0,0' in argv
        assert '--window-size=1200,700' in argv
        assert not any(arg.startswith(('--app=', '--kiosk', '--start-fullscreen')) for arg in argv)
        assert '--user-data-dir=' + str(home / profile) in argv
        assert '--remote-debugging-address=127.0.0.1' in argv
        assert '--remote-debugging-port=9222' in argv
        assert not any(arg.startswith(('--test-type', '--disable-infobars')) for arg in argv)
        assert preferences.read_text() == saved_preferences


@pytest.mark.parametrize('selection', ['firefox', 'brave; touch injected', '$(touch injected)'])
def test_shared_browser_launcher_rejects_arbitrary_commands(tmp_path, selection):
    script = Path(__file__).parents[1] / 'dream/bots/computer_image/launch-browser.sh'
    before = set(tmp_path.iterdir())
    result = subprocess.run(['/bin/bash', str(script)], cwd=tmp_path, env={
        'HOME': str(tmp_path / 'missing-home'), 'PATH': str(tmp_path),
        'DREAM_COMPUTER_BROWSER': selection}, capture_output=True, text=True, timeout=3)
    assert result.returncode == 64
    assert result.stderr == 'Unsupported computer browser\n'
    assert set(tmp_path.iterdir()) == before


def test_invalid_protected_mode_fails_before_startup(tmp_path):
    # Kept from the removed protected-browser tests (DREAM-731): both entrypoints still read this flag at every
    # start of the ordinary computer, and an unknown value must stop them before anything is touched.
    image = Path(__file__).parents[1] / 'dream/bots/computer_image'
    before = set(tmp_path.iterdir())
    for script in ('start.sh', 'launch-browser.sh'):
        result = subprocess.run(['bash', str(image / script)], env={
            'PATH': '/usr/bin:/bin', 'HOME': str(tmp_path), 'DREAM_COMPUTER_PROTECTED': 'invalid'},
            capture_output=True, text=True, timeout=3)
        assert result.returncode == 64 and result.stderr == 'Invalid protected computer mode\n'
    assert set(tmp_path.iterdir()) == before
