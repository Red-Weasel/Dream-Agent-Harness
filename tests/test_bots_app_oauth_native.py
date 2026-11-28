"""Opt-in actual Dream GTK/WebKit app authorization on private CPU Xvfb.

The authenticated ASGI host uses deterministic OAuth actions. This proves
native rendering/keyboard behavior, not real MCP transport or keyring behavior.
All data and screenshots are synthetic; no owner display/account/model is used.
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
    from gi.repository import Gtk, Gdk, GdkX11
    desktop.Onboarding.load_catalog = lambda self: None
    desktop.DreamWindow._poll = lambda self: True
    desktop.DreamWindow._poll_engine = lambda self: True
    desktop.Gtk.main_quit = lambda: None
    handoffs = []
    desktop.DreamWindow._open_in_default_browser = lambda self, uri: handoffs.append(uri)
    assert Gtk.init_check()[0], 'Private Xvfb could not initialize GTK'
    window = desktop.DreamWindow(sys.executable, str(folder), [], autostart=False)
    window.resize(1440, 1000)
    window.bots_address = (url.split('/#')[0].rstrip('/'), url.split('#token=', 1)[1])
    resources = []
    window.bots_view.connect('resource-load-started', lambda view, resource, request: resources.append(request.get_uri()))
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
                value = view.run_javascript_finish(response).get_js_value().to_json(0)
                result.append((True, json.loads(value) if value is not None else None))
            except Exception as error:
                result.append((False, type(error).__name__ + ': ' + str(error)))
        window.bots_view.run_javascript(expression, None, done, None)
        wait(lambda: result, 'Native JavaScript callback did not return', timeout=5)
        assert result[0][0], str(result[0][1])
        return result[0][1]

    def element(selector):
        return 'document.querySelector(' + json.dumps(selector) + ')'

    def key(*keys):
        subprocess.run(['xdotool', 'key', '--clearmodifiers', *keys], check=True, timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def focus(selector):
        node = element(selector)
        wait(lambda: js(f'!!({node}) && !({node}).disabled'), 'Control unavailable: ' + selector)
        window.bots_view.grab_focus()
        xid = GdkX11.X11Window.get_xid(window.get_window())
        subprocess.run(['xdotool', 'windowfocus', '--sync', str(xid)], check=True, timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        drain()
        js(f'({node}).scrollIntoView({{block:"center"}}); ({node}).focus(); true')
        wait(lambda: js(f'document.activeElement === ({node})'), 'Native focus failed: ' + selector)

    def fill(selector, value):
        focus(selector)
        key('ctrl+a')
        subprocess.run(['xdotool', 'type', '--clearmodifiers', '--delay', '12', value],
                       check=True, timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait(lambda: js(f'({element(selector)})?.value') == value, 'Native typing failed: ' + selector)

    def activate(selector):
        focus(selector)
        key('Return')

    def open_connection(action, title):
        activate('[data-key="prefs:apps:' + action + ':native-fixture"]')
        dialog = element('dialog[open][aria-label="' + title + '"]')
        # xdotool returns after delivering X11 events; WebKit may process the
        # activation after a subsequent JavaScript evaluation has already run.
        wait(lambda: js(f'!!({dialog})'), 'Connection dialog did not open: ' + title)

    def button(text):
        expression = ('[...document.querySelectorAll("dialog[open] button")].find(n=>n.textContent.trim()===' + json.dumps(text) + ')')
        wait(lambda: js(f'!!({expression}) && !({expression}).disabled'), 'Button unavailable: ' + text)
        # Mark only the intended existing control; activation remains a native key.
        js(f'({expression}).setAttribute("data-native-action", "current"); true')
        activate('[data-native-action="current"]')
        js('document.querySelector("[data-native-action=current]")?.removeAttribute("data-native-action"); true')

    def status_contains(text):
        return js('document.querySelector("dialog[open] [role=status]")?.textContent.includes(' + json.dumps(text) + ')')

    def capture(name, panel='dialog[open]', narrower_than=None, verify=True):
        geometry, previous, stable_since = None, None, time.monotonic()
        def settled():
            nonlocal geometry, previous, stable_since
            geometry = js('''(() => {
                const n=document.querySelector(SELECTOR), b=n.getBoundingClientRect();
                return {width:innerWidth,height:innerHeight,left:b.left,right:b.right,top:b.top,bottom:b.bottom,
                        scrollWidth:n.scrollWidth,clientWidth:n.clientWidth};
            })()'''.replace('SELECTOR', json.dumps(panel)))
            allocated = (window.bots_view.get_allocated_width(), window.bots_view.get_allocated_height())
            sample = (geometry, allocated)
            if sample != previous:
                previous, stable_since = sample, time.monotonic()
            zoom = window.bots_view.get_zoom_level()
            return (abs(geometry['width'] - allocated[0] / zoom) <= 1 and
                    abs(geometry['height'] - allocated[1] / zoom) <= 1 and
                    (narrower_than is None or geometry['width'] < narrower_than) and
                    time.monotonic() - stable_since >= .4)
        if verify:
            wait(settled, 'Native geometry did not settle: ' + name)
            assert 0 <= geometry['left'] < geometry['right'] <= geometry['width'] + 1, geometry
            assert 0 <= geometry['top'] < geometry['bottom'] <= geometry['height'] + 1, geometry
            assert geometry['scrollWidth'] <= geometry['clientWidth'] + 1, geometry
            facts.setdefault('capture_geometry', {})[name] = geometry
        drain()
        native = window.get_window()
        pixbuf = Gdk.pixbuf_get_from_window(native, 0, 0, native.get_width(), native.get_height())
        assert pixbuf is not None
        pixbuf.savev(str(folder / name), 'png', [], [])

    try:
        wait(lambda: js('!!window.DreamBots'), 'Bots did not load')
        js('window.nativeErrors=[]; addEventListener("error",e=>nativeErrors.push(e.message)); addEventListener("unhandledrejection",e=>nativeErrors.push(String(e.reason))); true')
        js('DreamBots.act("prefs",{view:"apps"}); true')
        open_connection('oauth', 'Sign in to native-fixture')
        fill('dialog[open] [aria-label="Public client ID"]', 'native-public-client')
        assert js('document.querySelector("dialog[open]").innerText.includes("tools:read")')
        assert not (folder / 'started').exists()
        capture('native-oauth-disclosure-1440.png')
        button('Start authorization')
        wait(lambda: status_contains('Preparing'), 'Asynchronous start state was not shown')
        wait(lambda: len(window._bots_popups) == 1, 'The native user gesture did not reserve a popup')
        assert not handoffs
        facts['native_reserved_before_authorization_url'] = True
        (folder / 'allow-authorization').touch()
        wait(lambda: len(handoffs) == 1, 'Validated authorization URL did not leave through native handoff')
        assert handoffs == ['https://authorization.example.test:8443/authorize?state=synthetic-native']
        assert window.bots_view.get_uri().startswith(url.split('/#')[0])
        wait(lambda: not window._bots_popups, 'Native authorization popup was not disposed after handoff')
        facts['native_external_handoff_once'] = True
        wait(lambda: status_contains('Waiting'), 'Authorizing status missing')
        link = 'dialog[open] a[href]'
        focus(link)
        key('shift+Tab')
        wait(lambda: js('document.activeElement.textContent') == 'Close', 'Reverse Tab did not wrap from authorization link')
        key('Tab')
        wait(lambda: js('document.activeElement.tagName') == 'A', 'Tab did not wrap to authorization link')
        facts['native_link_keyboard_focus'] = True
        capture('native-oauth-authorizing-1440.png')
        wide = js('innerWidth')
        window.resize(720, 900)
        capture('native-oauth-authorizing-narrow.png', narrower_than=wide)
        button('Cancel authorization')
        wait(lambda: status_contains('Cleanup needs retry'), 'Incomplete cleanup was not shown')
        capture('native-oauth-cleanup-narrow.png')
        button('Close')
        wait(lambda: js('!document.querySelector("dialog.bt-app-dialog")'), 'Authorization modal did not close')
        wait(lambda: js('document.activeElement.dataset.key') == 'prefs:apps:oauth:native-fixture', 'OAuth opener focus was not restored')
        assert js('document.body.innerText.includes("cleanup-required")')
        open_connection('oauth', 'Sign in to native-fixture')
        wait(lambda: status_contains('Cleanup needs retry'), 'Reopening lost cleanup state')
        assert (folder / 'cancel-count').read_text() == '1', 'Reopening replayed cancellation'
        button('Retry cancellation')
        wait(lambda: status_contains('cancelled'), 'Explicit cancellation retry did not settle cleanup')
        facts['native_cleanup_retained_manual_retry'] = True
        key('Escape')
        wait(lambda: js('!document.querySelector("dialog.bt-app-dialog")'), 'Escape did not close OAuth modal')
        js('void DreamBotsTransport.dispatch("fixture-connect",{}); true')
        open_connection('oauth-disconnect', 'Disconnect native-fixture')
        capture('native-oauth-disconnect-narrow.png')
        button('Disconnect authorization')
        wait(lambda: js('!document.querySelector("dialog.bt-app-dialog")'), 'Disconnect did not finish')
        switch = element('[role=switch][aria-label="native-fixture"]')
        wait(lambda: js(f'({switch})?.getAttribute("aria-checked")') == 'false', 'Disconnect enabled the connection')
        facts['native_disconnect_stays_off'] = True
        facts['handoffs'] = handoffs
        facts['javascript_errors'] = js('nativeErrors')
        origin = url.split('/#')[0].rstrip('/')
        facts['external_resource_requests'] = sum(not uri.startswith((origin + '/', 'data:', 'blob:' + origin + '/', 'about:')) for uri in resources)
        assert not facts['javascript_errors'], facts['javascript_errors']
        assert facts['external_resource_requests'] == 0
        assert len(handoffs) == 1
    except BaseException as error:
        facts['error'] = type(error).__name__ + ': ' + str(error)
        with contextlib.suppress(Exception):
            facts['active_element'] = js('({tag:document.activeElement?.tagName,text:document.activeElement?.textContent})')
            facts['body_excerpt'] = js('document.body.innerText.slice(-1800)')
            capture('native-oauth-failure.png', verify=False)
        raise
    finally:
        (folder / 'native-facts.json').write_text(json.dumps(facts, indent=2))
        window.bots_address = None
        window.destroy()


if __name__ == '__main__':
    native_driver(sys.argv[2], Path(sys.argv[3]))
else:
    from test_bots_host import setup  # noqa: F401

    @pytest.mark.skipif(os.environ.get('DREAM_TEST_NATIVE_APP_OAUTH') != '1',
                       reason='Explicit private native WebKit app authorization acceptance')
    async def test_real_native_app_oauth_keyboard_handoff_and_cleanup(setup, tmp_path):
        if not all(shutil.which(name) for name in ('xvfb-run', 'xdotool')):
            pytest.skip('Private Xvfb and xdotool required')
        folder = tmp_path / 'native-oauth-evidence'
        folder.mkdir()
        row = dict(id='native-fixture', name='native-fixture', connection_id='native-connection', revision='revision-1',
                   about='HTTP MCP · resource.example.test', transport='http', on=False, configured=False, state='off',
                   parent=None, editable=True, deletable=True, auth='none', credential_configured=False)
        record, actions = {}, []
        metadata = dict(resource_host='resource.example.test', authorization_host='authorization.example.test',
                        scopes=['tools:read'], issuer_choices=[], requires_issuer_choice=False,
                        registration=dict(client_id_entry=True, dynamic_advertised=False, cimd_configured=False))
        original_snapshot = setup.host.snapshot
        def snapshot():
            data = copy.deepcopy(original_snapshot())
            data['APPS'] = {'servers': [copy.deepcopy(row)], 'plugins': [], 'skills': 0}
            return data
        async def action(body):
            kind, p = body['type'], body.get('p', {})
            actions.append(copy.deepcopy(body))
            if kind == 'server-oauth-current':
                return record or dict(state='idle', connection_id=row['id'], revision=row['revision'], authorization_url=None)
            if kind == 'server-oauth-discover':
                return metadata
            if kind == 'server-oauth-start':
                assert p == dict(id='native-fixture', expected_revision='revision-1', client_id='native-public-client', registration='preregistered')
                record.update(id='native-attempt', connection_id=row['id'], revision=row['revision'], state='discovering',
                              message='Preparing authorization.', authorization_url=None, **metadata)
                (folder / 'started').touch()
                return record
            if kind == 'server-oauth-status':
                assert p == dict(attempt_id='native-attempt')
                if record['state'] == 'discovering' and (folder / 'allow-authorization').exists():
                    record.update(state='authorizing', message='Waiting for browser authorization.',
                                  authorization_url='https://authorization.example.test:8443/authorize?state=synthetic-native')
                return record
            if kind == 'server-oauth-cancel':
                count = sum(a['type'] == kind for a in actions)
                record.update(state='cleanup-required' if count == 1 else 'cancelled', authorization_url=None,
                              message='Cleanup needs retry.' if count == 1 else 'Authorization cancelled.')
                (folder / 'cancel-count').write_text(str(count))
                return record
            if kind == 'fixture-connect':
                row.update(auth='oauth', credential_configured=True, revision='revision-connected')
                setup.server.push(snapshot())
                return {}
            if kind == 'server-oauth-disconnect':
                assert p == dict(id='native-fixture', expected_revision='revision-connected')
                row.update(auth='none', credential_configured=False, revision='revision-disconnected')
                setup.server.push(snapshot())
                return {'message': 'Authorization removed.'}
            raise AssertionError('Unexpected synthetic native action: ' + kind)
        setup.server.state_provider = snapshot
        setup.server.on_act = action
        environment = dict(os.environ, LIBGL_ALWAYS_SOFTWARE='1', WEBKIT_DISABLE_DMABUF_RENDERER='1',
                           GDK_BACKEND='x11', NO_AT_BRIDGE='1', GSETTINGS_BACKEND='memory', GIO_USE_VFS='local',
                           PYTHONDONTWRITEBYTECODE='1', DREAM_ROOT=str(tmp_path / 'native-state'),
                           DREAM_BOTS_ROOT=str(tmp_path / 'bots'),
                           PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / '.venv/lib/python3.12/site-packages'))))
        for name in ('DISPLAY', 'WAYLAND_DISPLAY', 'BROADWAY_DISPLAY', 'DREAM_DESKTOP_SESSION_FILE', 'DBUS_SESSION_BUS_ADDRESS'):
            environment.pop(name, None)
        for name in ('XDG_RUNTIME_DIR', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME'):
            path = tmp_path / name.lower()
            path.mkdir(mode=0o700)
            environment[name] = str(path)
        process = None
        try:
            await setup.server.start()
            with (folder / 'driver.stdout').open('w') as stdout, (folder / 'driver.stderr').open('w') as stderr:
                process = subprocess.Popen(['xvfb-run', '-a', '-s', '-screen 0 1920x1200x24 -nolisten tcp',
                                            '/usr/bin/python3', __file__, '--driver', setup.server.url, str(folder)],
                                           cwd=ROOT, env=environment, stdout=stdout, stderr=stderr, start_new_session=True)
                async with asyncio.timeout(150):
                    while process.poll() is None:
                        await asyncio.sleep(.05)
            assert process.returncode == 0, ((folder / 'driver.stderr').read_text() + (folder / 'driver.stdout').read_text())[-6000:]
            facts = json.loads((folder / 'native-facts.json').read_text())
            assert all(facts.get(name) for name in ('native_window', 'software_rendering', 'native_reserved_before_authorization_url',
                'native_external_handoff_once', 'native_link_keyboard_focus', 'native_cleanup_retained_manual_retry', 'native_disconnect_stays_off'))
            assert not row['configured'] and not row['on'] and not row['credential_configured'] and not setup.fleet
            assert sum(a['type'] == 'server-oauth-start' for a in actions) == 1
            assert sum(a['type'] == 'server-oauth-cancel' for a in actions) == 2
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
