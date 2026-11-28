"""Opt-in real Dream WebKit Nested peer receipt journey on private software-rendered Xvfb.

Uses a temporary authenticated Studio host, synthetic EventBus rows and owner-control replies. No model,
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
    browser_requests = []
    desktop.DreamWindow._open_in_default_browser = lambda self, uri: browser_requests.append(uri)
    window = desktop.DreamWindow(sys.executable, str(folder), [], autostart=False)
    window.resize(1440, 1000)
    window.address_info = (url.split('/#')[0].rstrip('/'), url.split('#token=', 1)[1])
    window.connected = True
    window.session_id = 'native-nested-fixture'
    resources = []
    window.studio.connect('resource-load-started', lambda view, resource, request: resources.append(request.get_uri()))
    window.studio.load_uri(url.replace('/#', '/?companion=1#'))
    window.studio_stack.set_visible_child_name('web')
    window.navigate('nested')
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
        window.studio.run_javascript(expression, None, done, None)
        wait(lambda: result, 'Native JavaScript callback did not return', timeout=5)
        assert result[0][0], 'Native document evaluation failed: ' + str(result[0][1])
        return result[0][1]

    def element(selector):
        return 'document.querySelector(' + json.dumps(selector) + ')'

    def native_key(*arguments):
        subprocess.run(['xdotool', *arguments], check=True,
                       timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def native_focus():
        window.studio.grab_focus()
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

    def capture(name, *, panel="#nd-drawer", narrower_than=None, verify=True):
        geometry = None
        last = None
        stable_since = time.monotonic()

        def settled():
            nonlocal geometry, last, stable_since
            geometry = js('''(() => {
              const element = document.querySelector(PANEL);
              const panel = element.getBoundingClientRect();
              const body = element;
              return {width:innerWidth,height:innerHeight,left:panel.left,right:panel.right,
                      top:panel.top,bottom:panel.bottom,bodyWidth:body.clientWidth,
                      bodyScrollWidth:body.scrollWidth};
            })()'''.replace('PANEL', json.dumps(panel)))
            allocated = (window.studio.get_allocated_width(), window.studio.get_allocated_height())
            sample = (geometry, allocated)
            if sample != last:
                last, stable_since = sample, time.monotonic()
            zoom = window.studio.get_zoom_level()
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

    win = '.nd-win[data-run-id="r-1"]'
    peer_text = 'Received peer message from <img src=x onerror=alert(1)>: "Finding A"'
    lost_text = 'Peer message from researcher not delivered: worker stopped before its next request.'
    try:
        wait(lambda: js('document.querySelector("#stat")?.textContent') == 'Ready', 'Studio did not become Ready')
        js('window.nativeErrors=[]; window.nativeAlerts=[]; window.alert=t=>nativeAlerts.push(String(t)); addEventListener("error",e=>nativeErrors.push(e.message)); addEventListener("unhandledrejection",e=>nativeErrors.push(String(e.reason))); true')
        window.navigate('nested')
        wait(lambda: js('document.documentElement.dataset.dreamView') == 'nested', 'Native Nested navigation failed')
        (folder / 'ready').touch()
        wait(lambda: js(f'!!({element(win)})'), 'Synthetic worker event did not render')
        fill(win + ' .nd-say textarea', 'Owner note')
        native_key('key', '--clearmodifiers', 'Return')
        wait(lambda: js(f'({element(win + " .nd-say-wait")}).textContent') == '1 waiting', 'Owner pending acknowledgement absent')
        facts['owner_pending_before_peer'] = 1
        (folder / 'peer').touch()
        wait(lambda: js(f'({element(win + " .nd-headline")}).textContent') == peer_text, 'Peer receipt did not render')
        assert js(f'({element(win + " .nd-say-wait")}).textContent') == '1 waiting'
        focus('.nd-pips .nd-pip[data-run-id="r-1"]')
        native_key('key', '--clearmodifiers', 'Return')
        wait(lambda: js('document.querySelectorAll("#nd-detail .nd-e-peer").length') == 1, 'Peer transcript entry missing')
        assert js('document.querySelector("#nd-detail .nd-e-peer .nd-badge").textContent') == 'Peer message'
        assert js('document.querySelector("#nd-detail .nd-e-peer").textContent.includes(' + json.dumps(peer_text) + ')')
        assert js('document.querySelectorAll("#nd-detail .nd-e-peer img").length') == 0
        capture('native-nested-peer-1440.png')
        (folder / 'lost').touch()
        wait(lambda: js('document.querySelectorAll("#nd-detail .nd-e-peer").length') == 2, 'Undelivered peer entry missing')
        assert js('document.querySelectorAll("#nd-detail .nd-e-peer")[1].textContent.includes(' + json.dumps(lost_text) + ')')
        assert js(f'({element(win + " .nd-say-wait")}).textContent') == '1 waiting'
        assert js('document.querySelector("#nd-detail .nd-state").textContent') == 'Working'
        facts['owner_pending_after_both_peer_events'] = 1
        wide = js('innerWidth')
        window.resize(720, 900)
        capture('native-nested-peer-720.png', narrower_than=wide)
        (folder / 'owner').touch()
        wait(lambda: js(f'({element(win + " .nd-say-wait")}).textContent') == '', 'Owner receipt did not clear owner pending')
        assert js('document.querySelector("#nd-detail .nd-e-msg:not(.nd-e-peer) .nd-badge").textContent') == 'Your message'
        facts['owner_pending_after_owner_receipt'] = 0
        capture('native-nested-owner-720.png')
        button('All agents', '#nd-detail')
        wait(lambda: js('document.querySelector("#nd-detail").hidden'), 'Keyboard Back did not return to worker list')
        native_key('key', '--clearmodifiers', 'Escape')
        wait(lambda: js('document.querySelector("#nd-drawer").getAttribute("aria-hidden")') == 'true', 'Escape did not close drawer')
        wait(lambda: js('document.activeElement.matches(\'.nd-pips .nd-pip[data-run-id="r-1"]\')'), 'Drawer close did not return keyboard focus')
        facts['keyboard_back_escape_focus_return'] = True
        facts['malicious_sender_rendered_as_text'] = True
        facts['javascript_errors'] = js('nativeErrors')
        facts['script_alerts'] = js('nativeAlerts')
        origin = url.split('/#')[0].rstrip('/')
        facts['external_resource_requests'] = sum(not uri.startswith((origin + '/', 'data:', 'blob:' + origin + '/', 'about:')) for uri in resources)
        facts['external_browser_requests'] = len(browser_requests)
        assert not facts['javascript_errors'] and not facts['script_alerts']
        assert facts['external_resource_requests'] == 0 and not browser_requests
    except Exception:
        with contextlib.suppress(Exception):
            facts['body_excerpt'] = js('document.body.innerText.slice(-1800)')
            capture('native-nested-failure.png', verify=False)
        raise
    finally:
        (folder / 'native-facts.json').write_text(json.dumps(facts, indent=2))
        window.address_info = None
        window.destroy()


if __name__ == '__main__':
    native_driver(sys.argv[2], Path(sys.argv[3]))
else:
    @pytest.mark.skipif(os.environ.get('DREAM_TEST_NATIVE_NESTED_PEER') != '1',
                       reason='Explicit private native WebKit Nested peer acceptance')
    async def test_native_nested_peer_receipts_preserve_owner_queue(tmp_path, monkeypatch):
        if not all(shutil.which(name) for name in ('xvfb-run', 'xdotool')):
            pytest.skip('Private Xvfb and xdotool required')
        from dream.core.backends.base import Event
        from dream.gui.bus import EventBus
        from dream.gui.server import StudioServer
        monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
        folder = tmp_path / 'native-nested-peer-evidence'
        folder.mkdir()
        controls = []
        def owner_control(payload):
            if payload.get('action') == 'settings_get':
                return {'sections': []}
            if payload.get('action') == 'permission_mode_status':
                return {'mode': 'ask', 'modes': ['ask'], 'labels': {'ask': 'Ask'}}
            controls.append(payload)
            assert payload == {'action':'agent_message','run_id':'r-1','text':'Owner note'}
            return {'run_id':'r-1','agent':'writer','state':'running','pending':1}
        server = StudioServer(EventBus(), on_control=owner_control,
            session={'provider':'Fixture','model':'fixture','session_id':'native-nested-fixture'})
        def activity(kind, **fields):
            server.bus.publish(Event('agent_activity', dict(run_id='r-1',agent='writer',phase='subagent',kind=kind,**fields)))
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
        published = set()
        try:
            url = await server.start()
            with (folder / 'driver.stdout').open('w') as stdout, (folder / 'driver.stderr').open('w') as stderr:
                process = subprocess.Popen(['xvfb-run', '-a', '-s', '-screen 0 1920x1200x24 -nolisten tcp',
                                            '/usr/bin/python3', __file__, '--driver', url, str(folder)],
                                           env=environment, cwd=ROOT, stdout=stdout, stderr=stderr, start_new_session=True)
                async with asyncio.timeout(120):
                    while process.poll() is None:
                        for marker in ('ready', 'peer', 'lost', 'owner'):
                            if marker in published or not (folder / marker).exists():
                                continue
                            published.add(marker)
                            if marker == 'ready':
                                activity('status',status='running',text='Subagent started.')
                                activity('request',status='awaiting_response',request_index=1,model='fixture',context={'used':1024,'window':32768})
                                activity('response',status='received',request_index=1,text='Worker fixture ready.')
                            elif marker == 'peer':
                                activity('status',status='peer_message_received',text='Received peer message from <img src=x onerror=alert(1)>: "Finding A"')
                            elif marker == 'lost':
                                activity('status',status='peer_message_undelivered',text='Peer message from researcher not delivered: worker stopped before its next request.')
                            elif marker == 'owner':
                                activity('status',status='message_received',text='Received your message: "Owner note"')
                        await asyncio.sleep(.05)
            assert process.returncode == 0, ((folder / 'driver.stderr').read_text() +
                                           (folder / 'driver.stdout').read_text())[-6000:]
            facts = json.loads((folder / 'native-facts.json').read_text())
            assert all(facts.get(key) for key in ('native_window','software_rendering',
                       'keyboard_back_escape_focus_return','malicious_sender_rendered_as_text'))
            assert [facts[k] for k in ('owner_pending_before_peer','owner_pending_after_both_peer_events',
                                       'owner_pending_after_owner_receipt')] == [1,1,0]
            assert len(controls) == 1 and published == {'ready','peer','lost','owner'}
            (folder / 'controls.json').write_text(json.dumps(controls, indent=2))
        finally:
            if process is not None and process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
            await server.stop()
