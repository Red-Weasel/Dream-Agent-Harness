"""Opt-in real Dream WebKit Copilot settings journey on private software-rendered Xvfb.

Uses a temporary authenticated ASGI host and fake provider status. No model,
provider account, owner display, Docker service or global preference is used.
"""
import asyncio
import contextlib
import copy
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
    from gi.repository import Gtk, Gdk, GdkX11, WebKit2
    desktop.Onboarding.load_catalog = lambda self: None
    desktop.DreamWindow._poll = lambda self: True
    desktop.DreamWindow._poll_engine = lambda self: True
    desktop.Gtk.main_quit = lambda: None
    assert Gtk.init_check()[0], 'Private Xvfb could not initialize GTK'
    browser_requests = []
    desktop.DreamWindow._open_in_default_browser = lambda self, uri: browser_requests.append(uri)
    window = desktop.DreamWindow(sys.executable, str(folder), [], autostart=False)
    window.resize(1440, 1000)
    window.bots_address = (url.split('/#')[0].rstrip('/'), url.split('#token=', 1)[1])
    window.bots_view.load_uri(url)
    window.bots_stack.set_visible_child_name('web')
    window.navigate('bots')
    resources = []
    window.bots_view.connect('resource-load-started', lambda view, resource, request: resources.append(request.get_uri()))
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
                result.append((False, type(error).__name__ + ': ' + str(error)))
        window.bots_view.run_javascript(expression, None, done, None)
        wait(lambda: result, 'Native JavaScript callback did not return', timeout=5)
        assert result[0][0], 'Native document evaluation failed: ' + str(result[0][1])
        return result[0][1]

    def element(selector):
        return 'document.querySelector(' + json.dumps(selector) + ')'

    def native_key(*arguments):
        subprocess.run(['xdotool', *arguments], check=True,
                       timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def native_focus():
        window.bots_view.grab_focus()
        xid = GdkX11.X11Window.get_xid(window.get_window())
        native_key('windowfocus', '--sync', str(xid))
        drain()

    def focus(selector):
        node = element(selector)
        wait(lambda: js(f'!!({node}) && !({node}).disabled'), 'Control unavailable: ' + selector)
        native_focus()
        js(f'({node}).scrollIntoView({{block:"center"}}); ({node}).focus(); true')

    def fill(selector, value):
        focus(selector)
        native_key('key', '--clearmodifiers', 'ctrl+a')
        native_key('type', '--clearmodifiers', '--delay', '15', value)
        wait(lambda: js(f'({element(selector)})?.value') == value, 'Native text input failed: ' + selector)

    def open_settings(view):
        js('DreamBots.act("prefs", {view:' + json.dumps(view) + '}); true')
        wait(lambda: js('!!document.querySelector(".bt-dialog-body")'), 'Settings did not open')

    def capture(name, *, panel=".bt-dialog", narrower_than=None, verify=True):
        geometry = None
        last = None
        stable_since = time.monotonic()

        def settled():
            nonlocal geometry, last, stable_since
            geometry = js('''(() => {
              const element = document.querySelector(PANEL);
              const panel = element.getBoundingClientRect();
              const body = element.querySelector('.bt-dialog-body') || element;
              return {width:innerWidth,height:innerHeight,left:panel.left,right:panel.right,
                      top:panel.top,bottom:panel.bottom,bodyWidth:body.clientWidth,
                      bodyScrollWidth:body.scrollWidth};
            })()'''.replace('PANEL', json.dumps(panel)))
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


    def button(text, panel=''):
        expression = ('[...document.querySelectorAll(' + json.dumps(panel + ' button') + ')].find(n => '
                      '(n.getAttribute("aria-label") || n.textContent).trim() === ' + json.dumps(text) + ')')
        wait(lambda: js(f'!!({expression}) && !({expression}).disabled'), 'Button unavailable: ' + text)
        native_focus()
        js(f'({expression}).scrollIntoView({{block:"center"}}); ({expression}).focus(); true')
        wait(lambda: js(f'document.activeElement === ({expression})'), 'Button could not receive focus: ' + text)
        native_key('key', '--clearmodifiers', 'Return')

    try:
        wait(lambda: js('!!window.DreamBots'), 'Bots did not load')
        js('window.nativeErrors=[]; addEventListener("error",e=>nativeErrors.push(e.message)); addEventListener("unhandledrejection",e=>nativeErrors.push(String(e.reason))); true')
        open_settings('models')
        fill('[aria-label="Search providers"]', 'copilot')
        wait(lambda: js('document.querySelector(".bt-mlist").textContent.includes("Catalog unavailable")'), 'Empty catalog guidance absent')
        assert not js('!!document.querySelector(\'[aria-label="GitHub Copilot model"]\')')
        capture('native-copilot-empty-1440.png')
        button('Refresh Copilot models')
        wait(lambda: js('document.querySelector(".bt-mlist").textContent.includes("Could not refresh Copilot models. Try again.")'), 'Refresh failure was not actionable')
        button('Refresh Copilot models')
        select = '[aria-label="GitHub Copilot model"]'
        wait(lambda: js(f'!!({element(select)}) && !({element(select)}).disabled'), 'Catalog retry did not load choices')
        search = '[aria-label="Search GitHub Copilot models"]'
        fill(search, 'Fixture Two')
        wait(lambda: js(f'[...({element(select)}).options].map(n=>n.value)') == ['fixture-one','fixture-two'],
             'Model search did not retain the current choice and only the matching alternative')
        native_key('key', '--clearmodifiers', 'Escape')
        wait(lambda: js(f'({element(search)}).value') == '', 'Escape did not clear search')
        assert js('!!document.querySelector(".bt-dialog")'), 'Escape closed settings instead of clearing search'
        native_key('key', '--clearmodifiers', 'Down')
        wait(lambda: js(f'document.activeElement === ({element(select)})'), 'ArrowDown did not focus model selector')
        focus(select)
        native_key('key', '--clearmodifiers', 'End')
        wait(lambda: js(f'({element(select)}).value') == 'fixture-two', 'Native model selection failed')
        thinking = '[aria-label="GitHub Copilot thinking"]'
        focus(thinking)
        native_key('key', '--clearmodifiers', 'End')
        wait(lambda: js(f'({element(thinking)}).value') == 'high', 'Native effort selection failed')
        fill('[aria-label="GitHub Copilot context budget"]', '32768')
        fill('[aria-label="GitHub Copilot output limit"]', '2048')
        button('Save limits', 'form[aria-label="GitHub Copilot limits"]')
        wait(lambda: js('document.querySelector(\'form[aria-label="GitHub Copilot limits"]\').textContent.includes("Limits saved")'), 'Limits save did not finish')
        facts['catalog_failure_retry_search_keyboard_model_effort_limits'] = True
        capture('native-copilot-connected-1440.png')
        wide = js('innerWidth')
        window.resize(720, 900)
        capture('native-copilot-connected-720.png', narrower_than=wide)
        button('Sign out of GitHub Copilot')
        button('Confirm', 'dialog[aria-label="Sign out of GitHub Copilot?"]')
        wait(lambda: js(f'({element(select)})?.disabled'), 'Signed-out cached controls still enabled')
        assert all(js(f'({element(s)})?.disabled') for s in (select, search, thinking,
            '[aria-label="GitHub Copilot context budget"]', '[aria-label="GitHub Copilot output limit"]',
            'form[aria-label="GitHub Copilot limits"] button'))
        assert not js('[...document.querySelectorAll("button")].some(n=>n.textContent==="Refresh Copilot models")')
        facts['signed_out_cached_controls_disabled'] = True
        capture('native-copilot-signedout-720.png')
        button('Sign in to GitHub Copilot')
        wait(lambda: js('document.querySelector(\'[aria-label="GitHub Copilot sign-in"]\')?.textContent.includes("Code: TEST-CODE")'), 'Device code missing')
        capture('native-copilot-device-720.png')
        (folder / 'allow-connected').touch()
        wait(lambda: js('document.querySelector(".bt-mlist").textContent.includes("Signed in to GitHub")'), 'Device flow did not verify connected snapshot')
        assert not js(f'!!({element(select)})'), 'Sign-in invented choices without a catalog refresh'
        wait(lambda: browser_requests, 'Native popup did not request an external browser handoff')
        assert browser_requests == ['https://github.com/login/device'], browser_requests
        facts['device_code_native_handoff_and_verified_empty_catalog'] = True
        button('Close settings')
        wait(lambda: js('!document.querySelector(".bt-dialog")'), 'Keyboard close did not return to Bots')
        facts['keyboard_return_to_bots'] = True
        facts['javascript_errors'] = js('nativeErrors')
        origin = url.split('/#')[0].rstrip('/')
        facts['external_resource_requests'] = sum(not uri.startswith((origin + '/', 'data:', 'blob:' + origin + '/', 'about:')) for uri in resources)
        facts['external_browser_handoffs_intercepted'] = len(browser_requests)
        assert not facts['javascript_errors'], facts['javascript_errors']
        assert facts['external_resource_requests'] == 0
    except Exception:
        with contextlib.suppress(Exception):
            facts['body_excerpt'] = js('document.body.innerText.slice(-1800)')
            capture('native-copilot-failure.png', verify=False)
        raise
    finally:
        (folder / 'native-facts.json').write_text(json.dumps(facts, indent=2))
        window.bots_address = None
        window.destroy()


if __name__ == '__main__':
    native_driver(sys.argv[2], Path(sys.argv[3]))
else:
    from test_bots_host import setup

    @pytest.mark.skipif(os.environ.get('DREAM_TEST_NATIVE_COPILOT') != '1',
                       reason='Explicit private native WebKit Copilot acceptance')
    async def test_real_native_copilot_catalog_recovery_and_device_signin(setup, tmp_path):
        if not all(shutil.which(name) for name in ('xvfb-run', 'xdotool')):
            pytest.skip('Private Xvfb and xdotool required')
        folder = tmp_path / 'native-copilot-evidence'
        folder.mkdir()
        model = dict(signed=True, account='Signed in to GitHub', model='fixture-one', effort=None,
                     choices=[], context_window=None, max_output_tokens=None, output_limit_supported=True,
                     catalog_problem='Catalog unavailable; try refreshing.')
        original = setup.host.snapshot
        def snapshot():
            data = copy.deepcopy(original())
            data['ENGINES'] = [e for e in data['ENGINES'] if e['id'] != 'copilot']
            data['ENGINES'].append(dict(id='copilot', label='GitHub Copilot', mark=None,
                ready=bool(model['signed'] and model['choices']), reason='No enabled Copilot models available'))
            data['MODELS']['copilot'] = copy.deepcopy(model)
            data['PERMISSIONS']['copilot'] = [['ask', 'Ask before actions']]
            assert len(data['ENGINES']) == 6
            return data
        actions = []
        async def action(body):
            kind, payload = body['type'], body.get('p', {})
            if kind not in ('signin-status',) and payload.get('engine') != 'copilot':
                return await setup.host.act(body)
            actions.append(copy.deepcopy(body))
            if kind == 'model-catalog-refresh':
                if sum(a['type'] == kind for a in actions) == 1:
                    raise ValueError('Catalog fixture offline')
                model.update(choices=[['fixture-one','Fixture One',['low','high']],
                                      ['fixture-other','Other Model',['low','high']],
                                      ['fixture-two','Fixture Two',['low','high']]], catalog_problem='')
            elif kind == 'default-model': model['model'] = payload['model']
            elif kind == 'default-effort': model['effort'] = payload['effort']
            elif kind == 'default-limits': model.update({k:v for k,v in payload.items() if k != 'engine'})
            elif kind == 'signout': model.update(signed=False, account='')
            elif kind == 'signin-start':
                model.update(choices=[], catalog_problem='')
                return dict(login_id='fixture-login', state='pending', mode='device', user_code='TEST-CODE',
                            url='https://github.com/login/device', message='Enter the code in GitHub.')
            elif kind == 'signin-status':
                assert payload == {'id':'fixture-login'}
                if not (folder / 'allow-connected').exists():
                    return dict(state='pending')
                model.update(signed=True, account='Signed in to GitHub')
                return dict(state='connected', message='Connected to GitHub.')
            else: raise AssertionError('Unexpected synthetic Copilot action: ' + kind)
            setup.server.push(snapshot())
            return {'ok':True}
        setup.server.state_provider = snapshot
        setup.server.on_act = action
        # Intercept the provider boundary before any real OAuth/keyring/browser access.
        setup.server._signin_action = action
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
                async with asyncio.timeout(120):
                    while process.poll() is None:
                        await asyncio.sleep(.05)
            assert process.returncode == 0, ((folder / 'driver.stderr').read_text() +
                                           (folder / 'driver.stdout').read_text())[-6000:]
            facts = json.loads((folder / 'native-facts.json').read_text())
            assert all(facts.get(key) for key in ('native_window', 'software_rendering',
                'catalog_failure_retry_search_keyboard_model_effort_limits', 'signed_out_cached_controls_disabled',
                'device_code_native_handoff_and_verified_empty_catalog', 'keyboard_return_to_bots'))
            assert [(a['type'], a['p']) for a in actions[:5]] == [
                ('model-catalog-refresh', {'engine':'copilot'}),
                ('model-catalog-refresh', {'engine':'copilot'}),
                ('default-model', {'engine':'copilot','model':'fixture-two'}),
                ('default-effort', {'engine':'copilot','effort':'high'}),
                ('default-limits', {'engine':'copilot','context_window':32768,'max_output_tokens':2048})]
            assert actions[5]['type'] == 'signout' and actions[6]['type'] == 'signin-start'
            assert all(a['type'] == 'signin-status' for a in actions[7:])
            (folder / 'actions.json').write_text(json.dumps(actions, indent=2))
        finally:
            if process is not None and process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
            await setup.server.stop()
