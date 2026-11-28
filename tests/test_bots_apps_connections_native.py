"""Opt-in actual Dream GTK/WebKit connection controls on private CPU Xvfb.

The authenticated ASGI host uses deterministic connection actions. This proves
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
        # Navigation/focus use the same page state API; every form interaction
        # below is an actual X11 keyboard event delivered to WebKit.
        js('DreamBots.act("prefs",{view:"apps"}); true')
        activate('[data-key="prefs:apps:add"]')
        fill('dialog[open] [aria-label="Server ID"]', 'native-fixture')
        fill('dialog[open] [aria-label="Endpoint URL"]', 'https://fixture.invalid/mcp')
        auth = 'dialog[open] [aria-label="Authentication"]'
        focus(auth)
        key('End', 'Up')
        wait(lambda: js(f'({element(auth)}).value') == 'bearer', 'Native bearer selection failed')
        secret = 'dialog[open] [aria-label="New credential"]'
        fill(secret, 'synthetic-created-secret')
        assert js(f'({element(secret)}).type') == 'password'
        assert not js('document.querySelector("dialog[open]").innerText.includes("synthetic-created-secret")')
        capture('native-apps-create-1440.png')
        button('Add server')
        wait(lambda: js('!document.querySelector("dialog.bt-app-dialog")'), 'Add dialog did not dispose')
        switch = element('[role=switch][aria-label="native-fixture"]')
        wait(lambda: js(f'({switch})?.getAttribute("aria-checked")') == 'false', 'Created connection was not disabled')
        facts['native_keyboard_create_saved_disabled'] = True

        open_connection('edit', 'Edit native-fixture')
        assert js('document.querySelector("dialog[open] input[name=target]").value') == ''
        assert js(f'({element(secret)}).value') == ''
        assert js('document.querySelector("dialog[open] [aria-label=Transport]").disabled')
        focus(auth)
        key('End', 'Up')
        wait(lambda: js(f'({element(auth)}).value') == 'bearer', 'Edit bearer selection failed')
        fill(secret, 'synthetic-discarded-secret')
        js(f'window.discardedSecret={element(secret)}; true')
        assert js('discardedSecret.type') == 'password'
        button_save = 'dialog[open] button[type=submit]'
        focus(button_save)
        js('''window.nativeFocusEvents=[];
            window.nativeFocusDescription=n=>n ? {tag:n.tagName,type:n.getAttribute('type'),
                label:n.getAttribute('aria-label'),name:n.getAttribute('name'),key:n.dataset?.key} : null;
            for(const type of ['keydown','keyup','focusin'])document.addEventListener(type,e=>{
                nativeFocusEvents.push({type,key:e.key,code:e.code,keyCode:e.keyCode,which:e.which,
                    keyIdentifier:e.keyIdentifier,shift:e.shiftKey,prevented:e.defaultPrevented,
                    target:nativeFocusDescription(e.target),active:nativeFocusDescription(document.activeElement)});
                if(nativeFocusEvents.length>40)nativeFocusEvents.shift();
            }); true''')
        key('Tab')
        first = element('dialog[open] [aria-label="Server ID"]')
        wait(lambda: js(f'document.activeElement === ({first})'), 'Tab did not wrap to the first connection field')
        facts['native_tab_focus'] = js('nativeFocusDescription(document.activeElement)')
        key('shift+Tab')
        wait(lambda: js('document.activeElement === document.querySelector("dialog[open] button[type=submit]")'), 'Shift+Tab did not wrap to save')
        facts['native_shift_tab_focus'] = js('nativeFocusDescription(document.activeElement)')
        key('Escape')
        wait(lambda: js('!document.querySelector("dialog.bt-app-dialog")'), 'Escape did not dispose connection dialog')
        assert js('discardedSecret.value') == ''
        assert js('!!document.querySelector(".bt-dialog")'), 'Escape closed Settings too'
        wait(lambda: js('document.activeElement.dataset.key') == 'prefs:apps:edit:native-fixture', 'Edit opener focus was not restored')
        facts['native_secret_mask_clear_escape_tab_focus'] = True

        open_connection('edit', 'Edit native-fixture')
        focus('dialog[open] input[type=checkbox]')
        key('space')
        wait(lambda: js('document.querySelector("dialog[open] input[type=checkbox]").checked'), 'Target replacement did not enable')
        fill('dialog[open] [aria-label="Endpoint URL"]', 'https://replacement.invalid/mcp')
        focus(auth)
        key('Home', 'Down')
        wait(lambda: js(f'({element(auth)}).value') == 'none', 'Native authentication removal selection failed')
        (folder / 'stale-next-edit').touch()
        button('Save changes')
        wait(lambda: js('document.querySelector("dialog[open] [role=alert]").textContent.includes("Connection changed")'), 'Stale revision did not fail visibly')
        endpoint = element('dialog[open] [aria-label="Endpoint URL"]')
        assert js(f'({endpoint}).value') == 'https://replacement.invalid/mcp'
        capture('native-apps-stale-1440.png')
        wide = js('innerWidth')
        window.resize(720, 900)
        capture('native-apps-stale-720.png', narrower_than=wide)
        facts['native_stale_revision_preserves_draft'] = True
        key('Escape')
        wait(lambda: js('!document.querySelector("dialog.bt-app-dialog")'), 'Stale dialog did not close')

        js('void DreamBotsTransport.dispatch("fixture-hold",{}); true')
        wait(lambda: (folder / 'hold-started').exists(), 'Fixture write did not start')
        open_connection('verify', 'Verify native-fixture')
        assert not (folder / 'verify-started').exists(), 'Opening verification started a check'
        assert js('document.querySelector("dialog[open]").innerText.includes("not continuous connection health")')
        button('Start check')
        wait(lambda: status_contains('Checking initialize'), 'Check start blocked behind another write', timeout=5)
        button('Cancel check')
        wait(lambda: status_contains('Waiting for cleanup'), 'Cancellation blocked behind another write', timeout=5)
        assert not (folder / 'release-hold').exists()
        capture('native-apps-cancelling-720.png')
        (folder / 'finish-cancel').touch()
        wait(lambda: status_contains('cleanup completed'), 'Cancelled check did not reach completed cleanup')
        facts['native_verify_cancel_responsive_and_cleanup_status'] = True
        (folder / 'release-hold').touch()
        button('Close')
        wait(lambda: js('!document.querySelector("dialog.bt-app-dialog")'), 'Verification dialog did not close')
        open_connection('delete', 'Delete native-fixture')
        button('Delete connection')
        wait(lambda: js('!document.querySelector("dialog.bt-app-dialog")'), 'Delete dialog did not close')
        wait(lambda: js(f'!({switch})'), 'Deleted connection remains')
        capture('native-apps-empty-720.png', panel='.bt-dialog')
        facts['native_delete'] = True
        facts['narrow_webview_width'] = js('innerWidth')
        facts['javascript_errors'] = js('nativeErrors')
        origin = url.split('/#')[0].rstrip('/')
        facts['external_resource_requests'] = sum(not uri.startswith((origin + '/', 'data:', 'blob:' + origin + '/', 'about:')) for uri in resources)
        assert not facts['javascript_errors'], facts['javascript_errors']
        assert facts['external_resource_requests'] == 0
        assert not handoffs
    except BaseException as error:
        facts['error'] = type(error).__name__ + ': ' + str(error)
        with contextlib.suppress(Exception):
            facts['active_element'] = js('window.nativeFocusDescription ? nativeFocusDescription(document.activeElement) : {tag:document.activeElement?.tagName}')
            facts['focus_events'] = js('window.nativeFocusEvents || []')
            facts['body_excerpt'] = js('document.body.innerText.slice(-1800)')
            capture('native-apps-failure.png', verify=False)
        raise
    finally:
        (folder / 'release-hold').touch()
        (folder / 'native-facts.json').write_text(json.dumps(facts, indent=2))
        window.bots_address = None
        window.destroy()


if __name__ == '__main__':
    native_driver(sys.argv[2], Path(sys.argv[3]))
else:
    from test_bots_host import setup  # noqa: F401

    @pytest.mark.skipif(os.environ.get('DREAM_TEST_NATIVE_APPS_CONNECTIONS') != '1',
                       reason='Explicit private native WebKit Connected Apps acceptance')
    async def test_real_native_apps_connections_keyboard_and_recovery(setup, tmp_path):
        if not all(shutil.which(name) for name in ('xvfb-run', 'xdotool')):
            pytest.skip('Private Xvfb and xdotool required')
        folder = tmp_path / 'native-apps-evidence'
        folder.mkdir()
        rows, jobs, actions = {}, {}, []
        original_snapshot = setup.host.snapshot

        def snapshot():
            data = copy.deepcopy(original_snapshot())
            data['APPS'] = {'servers': list(copy.deepcopy(rows).values()), 'plugins': [], 'skills': 0}
            return data

        async def action(body):
            kind, p = body['type'], body.get('p', {})
            actions.append(copy.deepcopy(body))
            if kind == 'fixture-hold':
                (folder / 'hold-started').touch()
                while not (folder / 'release-hold').exists():
                    await asyncio.sleep(.02)
                return {}
            if kind == 'server-add':
                assert p['transport'] == 'http' and p['target'] == 'https://fixture.invalid/mcp'
                assert p['credential'] == {'kind': 'bearer', 'value': 'synthetic-created-secret'}
                row = dict(id=p['name'], name=p['name'], connection_id='native-connection', revision='revision-1',
                           about='HTTP MCP · fixture.invalid', transport='http', on=False, configured=False, state='off',
                           parent=None, editable=True, deletable=True, auth='keyring', credential_configured=True)
                rows[p['name']] = row
                setup.server.push(snapshot())
                return {'server': row, 'message': 'Server saved disabled.'}
            if kind == 'server-edit' and (folder / 'stale-next-edit').exists():
                (folder / 'stale-next-edit').unlink()
                rows[p['id']]['revision'] = 'revision-2'
                setup.server.push(snapshot())
                raise ValueError('Connection changed since this form opened. Reopen it before saving.')
            if kind in ('server-delete', 'server-verify-start'):
                assert p['expected_revision'] == rows[p['id']]['revision']
                if kind == 'server-delete':
                    del rows[p['id']]
                    setup.server.push(snapshot())
                    return {'removed': True, 'id': p['id'], 'message': 'Connection deleted.'}
                record = dict(job_id='native-job', id=p['id'], revision=p['expected_revision'], state='running',
                              started_at=time.time(), finished_at=None, tool_count=None, message='')
                jobs['native-job'] = record
                (folder / 'verify-started').touch()
                return record
            if kind in ('server-verify-status', 'server-verify-cancel'):
                record = jobs[p['job_id']]
                if kind == 'server-verify-cancel':
                    record['state'] = 'cancelling'
                elif record['state'] == 'cancelling' and (folder / 'finish-cancel').exists():
                    record.update(state='cancelled', finished_at=time.time())
                return record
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
            assert process.returncode == 0, ((folder / 'driver.stderr').read_text() +
                                           (folder / 'driver.stdout').read_text())[-6000:]
            facts = json.loads((folder / 'native-facts.json').read_text())
            assert all(facts.get(name) for name in ('native_window', 'software_rendering',
                'native_keyboard_create_saved_disabled', 'native_secret_mask_clear_escape_tab_focus',
                'native_stale_revision_preserves_draft', 'native_verify_cancel_responsive_and_cleanup_status', 'native_delete'))
            assert not rows and not setup.fleet
            assert jobs['native-job']['state'] == 'cancelled'
            edits = [a['p'] for a in actions if a['type'] == 'server-edit']
            assert edits == [{'id': 'native-fixture', 'expected_revision': 'revision-1', 'transport': 'http',
                              'target': 'https://replacement.invalid/mcp', 'clear_credential': True}]
            assert 'synthetic-discarded-secret' not in json.dumps(actions)
            # Do not persist even synthetic secret values in the action evidence.
            redacted = copy.deepcopy(actions)
            for item in redacted:
                if isinstance(item.get('p', {}).get('credential'), dict):
                    item['p']['credential']['value'] = '[synthetic credential redacted]'
            (folder / 'actions.json').write_text(json.dumps(redacted, indent=2))
        finally:
            (folder / 'release-hold').touch()
            if process is not None and process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
            await setup.server.stop()
