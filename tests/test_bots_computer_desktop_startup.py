"""Exercise entrypoint lifecycle with fake desktop processes, without Docker."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest


IMAGE = Path(__file__).parents[1] / 'dream/bots/computer_image'


@pytest.mark.parametrize('wm_delay', [0, .3, None])
@pytest.mark.parametrize('protected', [False, True])
def test_browser_close_leaves_desktop_and_launchers_running(tmp_path, wm_delay, protected):
    binaries = tmp_path / 'bin'
    binaries.mkdir()
    computer = tmp_path / 'computer'
    computer.mkdir()
    home = tmp_path / 'home'
    home.mkdir()
    for name in ('start.sh', 'launch-browser.sh', 'setup-desktop.sh', 'setup-desktop.py'):
        # Only installation paths change; the entrypoint's process logic is real.
        script = (IMAGE / name).read_text().replace('/opt/dream-computer', str(computer))
        script = script.replace('/tmp/runtime-dream', str(tmp_path / 'runtime'))
        (computer / name).write_text(script)
        (computer / name).chmod(0o700)

    scripts = {
        'Xvfb': 'exec sleep 60',
        'fluxbox': 'exit 0' if wm_delay is None else f'sleep {wm_delay}; touch "$HOME/wm-ready"; exec sleep 60',
        'xprop': '[[ -f "$HOME/wm-ready" ]] || exit 1\n'
                 'case "$*" in\n'
                 '  *"_NET_WORKAREA"*) echo "_NET_WORKAREA(CARDINAL) = 0, 0, 1280, 772" ;;\n'
                 '  *) echo "_NET_SUPPORTING_WM_CHECK(WINDOW): window id # 0x400" ;;\n'
                 'esac',
        'x11vnc': 'exec sleep 60',
        'pcmanfm': 'echo desktop-started >> "$HOME/events"; exec sleep 60',
        'xdpyinfo': 'exit 0',
        'dbus-launch': 'sleep 60 >/dev/null 2>&1 &\necho "DBUS_SESSION_BUS_PID=$!; DBUS_SESSION_BUS_ADDRESS=fixture;"',
        'brave-browser': '[[ -f "$HOME/wm-ready" ]] || echo browser-before-wm >> "$HOME/events"\n'
                         'printf "%s\\n" "$@" > "$HOME/browser-args"; echo browser-closed >> "$HOME/events"; exit 0',
        'python3': 'if [[ "$2" == --serialize ]]; then exec /bin/bash "$3" --serialized; fi\n' + f'if [[ "$1" == */setup-desktop.py ]]; then exec {sys.executable} "$@"; fi\n' + 'if [[ "$1" == */gateway.py ]]; then echo gateway-started >> "$HOME/events"; exec sleep 60; fi\nexit 0',
    }
    for name, body in scripts.items():
        path = binaries / name
        path.write_text('#!/bin/bash\n' + body + '\n')
        path.chmod(0o700)
    env = {**os.environ, 'HOME': str(home), 'PATH': str(binaries) + ':' + os.environ['PATH']}
    env.pop('DREAM_COMPUTER_BROWSER', None)
    env['DREAM_COMPUTER_PROTECTED'] = '1' if protected else '0'
    process = subprocess.Popen(['/bin/bash', str(computer / 'start.sh')], env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
    try:
        if wm_delay is None:
            assert process.wait(timeout=3) == 1
            assert not (home / 'browser-args').exists(), 'A failed window manager must not start a badly sized browser'
            return
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            events = (home / 'events').read_text() if (home / 'events').exists() else ''
            if all(event in events for event in ('browser-closed', 'gateway-started', 'desktop-started')):
                break
            time.sleep(.02)
        else:
            raise AssertionError('Desktop, browser and gateway did not start')
        time.sleep(.15)
        assert 'browser-before-wm' not in events, 'Browser maximization requires a ready window manager'
        assert process.poll() is None, 'Closing the browser must not terminate the desktop'
        profile = '.protected-browser-profile' if protected else '.brave-profile'
        assert '--user-data-dir=' + str(home / profile) in (home / 'browser-args').read_text()
        for name in ('Brave', 'Firefox', 'Terminal', 'Files'):
            launcher = home / 'Desktop' / (name + '.desktop')
            assert launcher.is_file() and os.access(launcher, os.X_OK)
            assert f'Name={name}' in launcher.read_text()
            assert f'({name})' in (home / '.fluxbox/menu').read_text()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=2)


def test_default_build_selects_brave_with_explicit_chromium_recovery():
    dockerfile = (IMAGE / 'Dockerfile').read_text()
    stages = [line for line in dockerfile.splitlines() if line.startswith('FROM ')]
    assert stages[-1] == 'FROM desktop AS brave'
    assert 'FROM desktop AS chromium' in stages[:-1]
