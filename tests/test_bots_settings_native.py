"""Opt-in real Dream WebKit settings journey on private software-rendered Xvfb.

Uses a temporary authenticated ASGI host and fake provider status. No model,
provider account, owner display, Docker service or global preference is used.
"""
import asyncio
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
    assert Gtk.init_check()[0], 'Private Xvfb could not initialize GTK'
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

    def wait(predicate, message, timeout=20):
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
                encoded = view.run_javascript_finish(response).get_js_value().to_json(0)
                result.append((True, json.loads(encoded) if encoded is not None else None))
            except Exception as error:
                result.append((False, type(error).__name__))
        window.bots_view.run_javascript(expression, None, done, None)
        wait(lambda: result, 'Native JavaScript callback did not return', timeout=5)
        assert result[0][0], 'Native document evaluation failed: ' + str(result[0][1])
        return result[0][1]

    def element(selector):
        return 'document.querySelector(' + json.dumps(selector) + ')'

    def native_key(*arguments):
        window.bots_view.grab_focus()
        xid = GdkX11.X11Window.get_xid(window.get_window())
        subprocess.run(['xdotool', 'windowfocus', '--sync', str(xid), *arguments], check=True,
                       timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def focus(selector):
        node = element(selector)
        wait(lambda: js(f'!!({node}) && !({node}).disabled'), 'Control unavailable: ' + selector)
        js(f'({node}).scrollIntoView({{block:"center"}}); ({node}).focus(); true')

    def activate(selector):
        focus(selector)
        native_key('key', '--clearmodifiers', 'Return')

    def fill(selector, value):
        focus(selector)
        native_key('key', '--clearmodifiers', 'ctrl+a')
        native_key('type', '--clearmodifiers', '--delay', '15', value)
        wait(lambda: js(f'({element(selector)})?.value') == value, 'Native text input failed: ' + selector)

    def checked(selector, value='true'):
        wait(lambda: js(f'({element(selector)})?.getAttribute("aria-checked")') == value,
             'Preference did not settle: ' + selector)

    def open_settings(view):
        js('DreamBots.act("prefs", {view:' + json.dumps(view) + '}); true')
        wait(lambda: js('!!document.querySelector(".bt-dialog-body")'), 'Settings did not open')

    def capture(name, *, narrower_than=None, verify=True):
        geometry = None
        last = None
        stable_since = time.monotonic()

        def settled():
            nonlocal geometry, last, stable_since
            geometry = js('''(() => {
              const panel = document.querySelector('.bt-dialog').getBoundingClientRect();
              const body = document.querySelector('.bt-dialog-body');
              return {width:innerWidth,height:innerHeight,left:panel.left,right:panel.right,
                      top:panel.top,bottom:panel.bottom,bodyWidth:body.clientWidth,
                      bodyScrollWidth:body.scrollWidth};
            })()''')
            allocated = (window.bots_view.get_allocated_width(), window.bots_view.get_allocated_height())
            sample = (geometry, allocated)
            if sample != last:
                last, stable_since = sample, time.monotonic()
            zoom = window.bots_view.get_zoom_level()
            synced = (abs(geometry['width'] - allocated[0] / zoom) <= 1 and
                      abs(geometry['height'] - allocated[1] / zoom) <= 1)
            resized = narrower_than is None or geometry['width'] < narrower_than
            return synced and resized and time.monotonic() - stable_since >= .4

        if verify:
            wait(settled, 'Native viewport/layout did not settle before ' + name)
            assert 0 <= geometry['left'] < geometry['right'] <= geometry['width'] + 1, geometry
            assert 0 <= geometry['top'] < geometry['bottom'] <= geometry['height'] + 1, geometry
            assert geometry['bodyScrollWidth'] <= geometry['bodyWidth'] + 1, geometry
            facts.setdefault('capture_geometry', {})[name] = geometry
        drain()
        native = window.get_window()
        pixbuf = Gdk.pixbuf_get_from_window(native, 0, 0, native.get_width(), native.get_height())
        assert pixbuf is not None
        pixbuf.savev(str(folder / name), 'png', [], [])

    try:
        wait(lambda: js('!!window.DreamBots'), 'Bots did not load')
        js('window.nativeErrors=[]; addEventListener("error",e=>nativeErrors.push(e.message)); addEventListener("unhandledrejection",e=>nativeErrors.push(String(e.reason))); true')
        open_settings('general')
        checked('[data-key="prefs:theme:dark"]')
        dark = js('getComputedStyle(document.querySelector("#dream-bots")).backgroundColor')
        activate('[data-key="prefs:theme:light"]')
        checked('[data-key="prefs:theme:light"]')
        light = js('getComputedStyle(document.querySelector("#dream-bots")).backgroundColor')
        assert dark != light, 'Theme changed selection without changing rendered colors'
        activate('[data-key="prefs:accent:black"]')
        checked('[data-key="prefs:accent:black"]')
        activate('[data-key="prefs:theme:system"]')
        checked('[data-key="prefs:theme:system"]')
        assert js('document.querySelector("#dream-bots").dataset.theme === (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark")')
        facts['system_matches_native_media'] = True
        activate('[data-key="prefs:theme:light"]')
        checked('[data-key="prefs:theme:light"]')
        for key in ('stream_replies', 'show_tool_activity', 'ask_before_external_email', 'ask_before_purchases', 'flag_unexpected_actions'):
            selector = '[data-key="prefs:' + key + '"]'
            activate(selector)
            checked(selector, 'false')
        capture('native-settings-general-1440.png')
        facts['appearance_and_toggles'] = True
        open_settings('models')
        search = '[aria-label="Search Claude models"]'
        fill(search, 'no such model')
        wait(lambda: js('document.body.innerText.includes("No matching models.")'), 'Model search did not filter')
        native_key('key', '--clearmodifiers', 'Escape')
        wait(lambda: js(f'({element(search)})?.value') == '', 'Escape did not clear model search')
        native_key('key', '--clearmodifiers', 'Down')
        wait(lambda: js('document.activeElement.getAttribute("aria-label")') == 'Claude model',
             'ArrowDown did not focus the native model selector')
        facts['native_model_search_keyboard'] = True
        fill('[aria-label="Search providers"]', 'Grok')
        fill('[aria-label="Grok context budget"]', '32768')
        fill('[aria-label="Grok output limit"]', '2048')
        (folder / 'fail-next-limits').touch()
        activate('[data-key="prefs:limits:save:grok"]')
        wait(lambda: js('document.querySelector("[aria-label=\\"Grok limits\\"] [role=alert]")?.textContent.includes("draft is kept")'), 'Refused save did not retain a visible recovery message')
        assert js('document.querySelector("[aria-label=\\"Grok context budget\\"]").value') == '32768'
        activate('[data-key="prefs:limits:save:grok"]')
        wait(lambda: js('document.querySelector("[aria-label=\\"Grok limits\\"] [role=status]")?.textContent.includes("Limits saved")'), 'Retry did not save limits')
        facts['failed_save_preserved_draft_and_retry'] = True
        fill('[aria-label="Search providers"]', 'Codex')
        assert js('document.querySelector("[aria-label=\\"Codex output limit\\"]").disabled')
        fill('[aria-label="Search providers"]', 'Grok')
        capture('native-settings-models-1440.png')
        wide_viewport = js('innerWidth')
        window.resize(720, 900)  # The production native window has a 720px minimum width.
        wait(lambda: 720 <= window.get_window().get_width() <= 740, 'Native minimum-width resize did not settle')
        capture('native-settings-models-720.png', narrower_than=wide_viewport)
        open_settings('general')
        capture('native-settings-general-720.png')
        facts['narrow_webview_width'] = js('innerWidth')
        facts['javascript_errors'] = js('nativeErrors')
        assert not facts['javascript_errors']
        js('window.nativeReloadMarker = true; true')
        window.bots_view.reload()
        wait(lambda: js('!window.nativeReloadMarker && !!window.DreamBots && document.querySelector("#dream-bots").dataset.theme === "light"'), 'Saved theme did not survive reload')
        assert js('document.querySelector("#dream-bots").dataset.accent') == 'black'
        open_settings('general')
        for key in ('stream_replies', 'show_tool_activity', 'ask_before_external_email', 'ask_before_purchases', 'flag_unexpected_actions'):
            checked('[data-key="prefs:' + key + '"]', 'false')
        open_settings('models')
        assert js('document.querySelector("[aria-label=\\"Grok context budget\\"]").value') == '32768'
        assert js('document.querySelector("[aria-label=\\"Grok output limit\\"]").value') == '2048'
        facts['reload_persistence'] = True
    except BaseException as error:
        facts['error'] = type(error).__name__ + ': ' + str(error)
        with contextlib.suppress(Exception):
            facts['body_excerpt'] = js('document.body.innerText.slice(-1800)')
            capture('native-settings-failure.png', verify=False)
        raise
    finally:
        (folder / 'native-facts.json').write_text(json.dumps(facts, indent=2))
        window.bots_address = None
        window.destroy()


if __name__ == '__main__':
    native_driver(sys.argv[2], Path(sys.argv[3]))
else:
    from dream.bots import settings
    from test_bots_host import setup

    @pytest.mark.skipif(os.environ.get('DREAM_TEST_NATIVE_SETTINGS') != '1',
                       reason='Explicit private native WebKit settings acceptance')
    async def test_real_native_settings_keyboard_persistence_and_recovery(setup, tmp_path):
        if not all(shutil.which(name) for name in ('xvfb-run', 'xdotool')):
            pytest.skip('Private Xvfb and xdotool required')
        folder = tmp_path / 'native-settings-evidence'
        folder.mkdir()
        original_act = setup.server.on_act
        async def act(body):
            marker = folder / 'fail-next-limits'
            if body.get('type') == 'default-limits' and marker.exists():
                marker.unlink()
                raise ValueError('Fixture refused this save')
            return await original_act(body)
        setup.server.on_act = act
        environment = dict(os.environ, LIBGL_ALWAYS_SOFTWARE='1', WEBKIT_DISABLE_DMABUF_RENDERER='1',
                           GDK_BACKEND='x11', NO_AT_BRIDGE='1', GSETTINGS_BACKEND='memory', GIO_USE_VFS='local',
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
        try:
            await setup.server.start()
            with (folder / 'driver.stdout').open('w') as stdout, (folder / 'driver.stderr').open('w') as stderr:
                process = subprocess.Popen(['xvfb-run', '-a', '-s', '-screen 0 1920x1200x24 -nolisten tcp',
                                            '/usr/bin/python3', __file__, '--driver', setup.server.url, str(folder)],
                                           env=environment, cwd=ROOT, stdout=stdout, stderr=stderr, start_new_session=True)
                async with asyncio.timeout(100):
                    while process.poll() is None:
                        await asyncio.sleep(.05)
            assert process.returncode == 0, ((folder / 'driver.stderr').read_text() +
                                           (folder / 'driver.stdout').read_text())[-6000:]
            facts = json.loads((folder / 'native-facts.json').read_text())
            assert all(facts.get(key) for key in ('native_window', 'software_rendering', 'appearance_and_toggles',
                       'system_matches_native_media', 'native_model_search_keyboard',
                       'failed_save_preserved_draft_and_retry', 'reload_persistence'))
            saved = settings.read()
            assert saved['preferences'] == dict(theme='light', accent='black', stream_replies=False,
                       show_tool_activity=False, ask_before_external_email=False, ask_before_purchases=False,
                       flag_unexpected_actions=False)
            assert saved['engines']['grok']['context_window'] == 32768
            assert saved['engines']['grok']['max_output_tokens'] == 2048
        finally:
            if process is not None and process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
            await setup.server.stop()
