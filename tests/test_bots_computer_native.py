"""Opt-in private Xvfb/WebKitGTK to real Docker desktop keyboard qualification.

No owner display, GPU, account, model, notification or keyring is used. The native
driver runs the production DreamWindow and the real noVNC frame. Only temporary
bot/computer resources are created, and the runtime destroys its volume finally.
"""
import asyncio
import base64
import contextlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]


def native_driver(url, folder):
    from dream.desktop import engine_controls
    engine_controls.served_model = lambda *a, **k: None
    from dream.desktop import window as desktop
    from gi.repository import Gtk, Gdk, GdkX11
    desktop.Onboarding.load_catalog = lambda self: None
    desktop.DreamWindow._poll = lambda self: True
    desktop.DreamWindow._poll_engine = lambda self: True
    desktop.Gtk.main_quit = lambda: None
    assert Gtk.init_check()[0], "Private Xvfb could not initialize GTK"
    window = desktop.DreamWindow(sys.executable, str(folder), [], autostart=False)
    window.resize(1440, 1000)
    window.bots_address = (url.split('/#')[0].rstrip('/'), url.split('#token=', 1)[1])
    window.bots_view.load_uri(url)
    window.bots_stack.set_visible_child_name('web')
    window.navigate('bots')
    facts = {'native_window': True, 'software_rendering': os.environ.get('LIBGL_ALWAYS_SOFTWARE') == '1'}

    def drain():
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)

    def wait(predicate, message, timeout=50):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            drain()
            if predicate():
                return
            time.sleep(.02)
        raise AssertionError(message)

    def js(expression):
        result = []
        def done(view, response, _):
            try:
                result.append((True, json.loads(view.run_javascript_finish(response).get_js_value().to_json(0))))
            except Exception as error:
                result.append((False, type(error).__name__))
        window.bots_view.run_javascript(expression, None, done, None)
        wait(lambda: result, 'Native JavaScript callback did not return', timeout=5)
        assert result[0][0], 'Native document evaluation failed'
        return result[0][1]

    def native_key(*arguments):
        window.bots_view.grab_focus()
        xid = GdkX11.X11Window.get_xid(window.get_window())
        subprocess.run(['xdotool', 'windowfocus', '--sync', str(xid), *arguments],
                       check=True, timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def button(name):
        expression = "[...document.querySelectorAll('button')].find(n => (n.getAttribute('aria-label') || n.textContent).trim() === " + json.dumps(name) + ")"
        wait(lambda: js(f'!!({expression}) && !({expression}).disabled'), f'Button unavailable: {name}')
        js(f'({expression}).focus(); true')
        native_key('key', '--clearmodifiers', 'Return')

    viewer = "document.querySelector('.bt-computer-remote')?.contentDocument"
    def connected():
        return js(f"!!({viewer})?.querySelector('canvas') && ({viewer}).querySelector('#status')?.hidden === true")

    def screenshot(name):
        drain()
        native = window.get_window()
        width, height = native.get_width(), native.get_height()
        pixbuf = Gdk.pixbuf_get_from_window(native, 0, 0, width, height)
        assert pixbuf is not None
        pixbuf.savev(str(folder / name), 'png', [], [])

    def type_canvas(command):
        wait(connected, 'Native noVNC session did not finish reconnecting')
        js(f"({viewer}).querySelector('canvas').focus(); true")
        native_key('type', '--clearmodifiers', '--delay', '25', command)
        native_key('key', '--clearmodifiers', 'Return')

    try:
        wait(lambda: js('!!window.DreamBots'), 'Bots UI did not load')
        js("document.querySelector('[data-key=\"head:who\"]').focus(); true")
        native_key('key', '--clearmodifiers', 'Return')
        button('Wake computer')
        wait(lambda: js("document.querySelector('.bt-computer-screen')?.naturalWidth > 0"), 'Computer preview did not load')
        screenshot('native-computer-preview.png')
        button('Open computer')
        button('Take control')
        wait(connected, 'Native noVNC canvas did not connect')
        facts['viewer_connected'] = True
        wait(connected, 'Native control canvas did not connect')
        (folder / 'input-ready').touch()
        wait(lambda: (folder / 'terminal-focused').exists(), 'Container terminal was not ready')
        type_canvas('printf native-webkit-proof > native-webkit.txt')
        (folder / 'typed').touch()
        wait(lambda: (folder / 'verified').exists(), 'Native key input did not reach the container')
        facts['native_keyboard_written'] = True
        screenshot('native-computer-expanded.png')
        button('Stop controlling and watch')
        wait(lambda: js("[...document.querySelectorAll('button')].some(n=>n.textContent.trim()==='Take control'&&!n.disabled)"),
             'Control was not released')
        wait(lambda: js("document.querySelector('.bt-computer-remote').hidden && !document.querySelector('.bt-computer-remote').hasAttribute('src')"), 'Control frame was not removed')
        (folder / 'readonly-ready').touch()
        wait(lambda: (folder / 'readonly-focused').exists(), 'Read-only terminal fixture was not ready')
        js("document.querySelector('.bt-computer-screen').focus(); true")
        native_key('type', '--clearmodifiers', '--delay', '25', 'printf forbidden > forbidden-native.txt')
        native_key('key', '--clearmodifiers', 'Return')
        (folder / 'readonly-typed').touch()
        wait(lambda: (folder / 'readonly-verified').exists(), 'Read-only keyboard barrier failed')
        facts['readonly_input_blocked'] = True
    except BaseException as error:
        facts['error'] = type(error).__name__ + ': ' + str(error)
        with contextlib.suppress(Exception):
            facts['body_excerpt'] = js("document.body.innerText.slice(-1500)")
            screenshot('native-computer-failure.png')
        raise
    finally:
        (folder / 'native-facts.json').write_text(json.dumps(facts))
        window.bots_address = None
        window.destroy()


if __name__ == '__main__':
    native_driver(sys.argv[2], Path(sys.argv[3]))
else:
    from dream.bots.computer_runtime import DockerComputerRuntime, ComputerError
    from test_bots_host import setup

    @pytest.mark.skipif(os.environ.get('DREAM_TEST_DOCKER_COMPUTER') != '1',
                        reason='Explicit private Docker/native WebKit acceptance')
    async def test_real_native_webkit_computer_keyboard_and_view_only(setup, tmp_path):
        if not all(shutil.which(name) for name in ('xvfb-run', 'xdotool', 'docker')):
            pytest.skip('Private Xvfb, xdotool and Docker required')
        runtime = DockerComputerRuntime(tmp_path / 'native-computers')
        setup.host.computers.runtime = runtime
        bot = setup.store.create('Native computer fixture', '', 'claude')
        folder = tmp_path / 'native-evidence'
        folder.mkdir()
        environment = dict(os.environ, LIBGL_ALWAYS_SOFTWARE='1', WEBKIT_DISABLE_DMABUF_RENDERER='1',
                           GDK_BACKEND='x11', NO_AT_BRIDGE='1', GSETTINGS_BACKEND='memory',
                           PYTHONDONTWRITEBYTECODE='1', DREAM_ROOT=str(tmp_path / 'native-state'),
                           DREAM_BOTS_ROOT=str(tmp_path / 'bots'),
                           PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / '.venv/lib/python3.12/site-packages'))))
        for key in ('DISPLAY', 'WAYLAND_DISPLAY', 'BROADWAY_DISPLAY', 'DREAM_DESKTOP_SESSION_FILE', 'DBUS_SESSION_BUS_ADDRESS'):
            environment.pop(key, None)
        for key in ('XDG_RUNTIME_DIR', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME'):
            path = tmp_path / key.lower()
            path.mkdir(mode=0o700)
            environment[key] = str(path)
        process = None

        async def waiting(filename, timeout=65):
            async with asyncio.timeout(timeout):
                while not (folder / filename).exists():
                    if process.poll() is not None:
                        facts = json.loads((folder / 'native-facts.json').read_text()) if (folder / 'native-facts.json').exists() else {}
                        raise AssertionError(f'Native driver exited before {filename}: {facts}')
                    await asyncio.sleep(.05)

        async def focus_terminal(capability):
            async with asyncio.timeout(15):
                while True:
                    result = await runtime.execute(bot.id, ['xdotool', 'search', '--class', 'XTerm', 'windowactivate', '--sync'], capability=capability)
                    if result['code'] == 0:
                        return
                    await asyncio.sleep(.1)

        try:
            await setup.server.start()
            process = subprocess.Popen(['xvfb-run', '-a', '-s', '-screen 0 1920x1200x24 -nolisten tcp',
                                        '/usr/bin/python3', __file__, '--driver', setup.server.url, str(folder)],
                                       env=environment, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True, start_new_session=True)
            await waiting('input-ready')
            capability = setup.host.computers._human[bot.id][0]
            await runtime.execute(bot.id, ['sh', '-c', 'xterm >/tmp/dream-native-xterm.log 2>&1 &'], capability=capability)
            await focus_terminal(capability)
            (folder / 'terminal-focused').touch()
            await waiting('typed')
            async with asyncio.timeout(12):
                while True:
                    with contextlib.suppress(ComputerError):
                        result = await runtime.files(bot.id, 'read', 'native-webkit.txt', capability=capability)
                        if base64.b64decode(result['data']) == b'native-webkit-proof':
                            break
                    await asyncio.sleep(.1)
            (folder / 'verified').touch()
            await waiting('readonly-ready')
            assert not setup.host.computers.controlled(bot.id)
            with pytest.raises(ComputerError):
                await runtime.validate_session(bot.id, capability, control=True)
            # Xterm retains focus inside the container after Release in the host UI.
            (folder / 'readonly-focused').touch()
            await waiting('readonly-typed')
            await asyncio.sleep(.5)
            files = await runtime.files(bot.id, 'list')
            assert 'forbidden-native.txt' not in {entry['name'] for entry in files['files']}
            (folder / 'readonly-verified').touch()
            async with asyncio.timeout(10):
                while process.poll() is None:
                    await asyncio.sleep(.05)
            stdout, stderr = process.communicate()
            assert process.returncode == 0, stderr[-4000:]
            facts = json.loads((folder / 'native-facts.json').read_text())
            assert all(facts.get(key) for key in ('native_window', 'software_rendering', 'viewer_connected',
                                                'native_keyboard_written', 'readonly_input_blocked'))
        finally:
            if process is not None:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.communicate(timeout=5)
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.communicate(timeout=5)
            await setup.server.stop()
            await runtime.destroy(bot.id, delete_home=True)
