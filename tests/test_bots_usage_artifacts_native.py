"""Opt-in real Dream WebKit usage/artifact journey on private software-rendered Xvfb.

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
    from gi.repository import Gtk, Gdk, GdkX11, WebKit2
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


    def button(text, panel='', *, pointer=False):
        expression = ('[...document.querySelectorAll(' + json.dumps(panel + ' button') + ')].find(n => '
                      '(n.getAttribute("aria-label") || n.textContent).trim() === ' + json.dumps(text) + ')')
        wait(lambda: js(f'!!({expression}) && !({expression}).disabled'), 'Button unavailable: ' + text)
        native_focus()
        js(f'({expression}).scrollIntoView({{block:"center"}}); ({expression}).focus(); true')
        wait(lambda: js(f'document.activeElement === ({expression})'), 'Button could not receive focus: ' + text)
        if pointer:
            center = js(f'(() => {{const r=({expression}).getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2];}})()')
            offset = window.bots_view.translate_coordinates(window, 0, 0)
            xid = GdkX11.X11Window.get_xid(window.get_window())
            native_key('mousemove', '--window', str(xid), str(round(offset[0]+center[0])),
                       str(round(offset[1]+center[1])), 'click', '1')
        else:
            native_key('key', '--clearmodifiers', 'Return')

    def select_text(selector, text, default='All bots'):
        focus(selector)
        # Native select type-ahead commits the choice without an extra activation key.
        native_key('key', '--clearmodifiers', 'Home')
        if text:
            native_key('type', '--clearmodifiers', '--delay', '20', text)
        wait(lambda: js(f'({element(selector)}).selectedOptions[0].textContent') == (text or default),
             'Native filter did not select ' + text)

    def count_artifacts(count):
        wait(lambda: js('document.querySelectorAll(".bt-artifact-item").length') == count,
             'Artifact filter did not produce ' + str(count) + ' items')

    library = 'dialog[aria-label="All bot artifacts"]'
    try:
        wait(lambda: js('!!window.DreamBots'), 'Bots did not load')
        js('window.nativeErrors=[]; addEventListener("error",e=>nativeErrors.push(e.message)); addEventListener("unhandledrejection",e=>nativeErrors.push(String(e.reason))); true')
        js('window.nativeEvents=[]; ["keydown","keyup","click"].forEach(k=>addEventListener(k,e=>{nativeEvents.push([k,e.key||"",e.target.getAttribute("aria-label")||e.target.textContent.slice(0,60)]);if(nativeEvents.length>30)nativeEvents.shift();},true)); true')
        open_settings('usage')
        wait(lambda: js('document.querySelector(".bt-usage")?.textContent.includes("2 observed runs")'), 'Observed usage did not load')
        assert js('[...document.querySelectorAll(".bt-usage-tokens dd")].slice(0,4).map(n=>n.textContent)') == ['120', 'Unknown', '0', 'Unknown']
        assert js('document.querySelector(".bt-usage").textContent.includes("2 reported · 1 missing · 1 partial")')
        capture('native-usage-1440.png')
        facts['usage_missing_zero_partial_distinct'] = True
        (folder / 'refresh-usage').touch()
        button('Refresh usage')
        wait(lambda: js('document.querySelector(".bt-usage")?.textContent.includes("3 observed runs")'), 'Keyboard refresh did not update usage')
        facts['usage_keyboard_refresh'] = True
        wide = js('innerWidth')
        window.resize(720, 900)
        capture('native-usage-720.png', narrower_than=wide)
        button('Close settings')
        window.resize(1440, 1000)
        wait(lambda: js('innerWidth') > wide - 1, 'Wide viewport did not restore')
        # The production sidebar opener is used; no transport method is substituted.
        activate('[data-key="side:artifacts"]')
        count_artifacts(3)
        assert not js('document.querySelector(".bt-artifacts-dialog").textContent.includes("reference.txt")')
        capture('native-artifacts-grid-1440.png', panel=library)
        button('List', library)
        wait(lambda: js('document.querySelector(".bt-artifact-items").dataset.layout') == 'list', 'List view did not activate')
        select_text('[aria-label="Filter by bot"]', 'Artist')
        count_artifacts(1)
        button('Preview picture.png', library)
        preview = 'dialog[aria-label="picture.png"]'
        wait(lambda: js(f'({element(preview + " img")})?.naturalWidth') == 8, 'Image blob did not decode')
        assert js(f'({element(preview + " img")}).src.startsWith("blob:")')
        facts['image_blob_rendered'] = True
        button('Download', preview)
        chooser = []
        def find_chooser():
            chooser[:] = [w for w in Gtk.Window.list_toplevels() if isinstance(w, Gtk.FileChooserDialog) and w.get_title() == 'Save bot file']
            return bool(chooser)
        wait(find_chooser, 'Native download Save dialog did not open')
        destination = folder / 'downloaded-picture.png'
        chooser[0].set_current_folder(str(folder))
        chooser[0].set_current_name(destination.name)
        wait(lambda: chooser[0].get_filename() == str(destination), 'Native save destination did not settle')
        chooser[0].response(Gtk.ResponseType.ACCEPT)
        wait(lambda: destination.exists() and destination.stat().st_size > 0, 'Native download did not finish')
        facts['native_save_dialog_download'] = True
        button('Close', preview)
        wait(lambda: js(f'!({element(preview)})'), 'Image preview did not close')
        select_text('[aria-label="Filter by bot"]', '')
        count_artifacts(3)
        select_text('[aria-label="Filter by file type"]', 'image')
        count_artifacts(1)
        select_text('[aria-label="Filter by file type"]', '', 'All file types')
        count_artifacts(3)
        fill('[aria-label="Search artifacts"]', 'report')
        count_artifacts(1)
        button('Preview report.html', library)
        preview = 'dialog[aria-label="report.html"]'
        frame = element(preview + ' iframe')
        wait(lambda: js(f'!!({frame})'), 'Static HTML frame did not open')
        assert js(f'({frame}).getAttribute("sandbox")') == ''
        assert js(f'({frame}).contentDocument === null'), 'Static frame unexpectedly shares owner origin'
        assert js(f'({frame}).srcdoc.includes("Content-Security-Policy") && ({frame}).srcdoc.includes("connect-src \'none\'")')
        assert not js(f'({frame}).srcdoc.includes(sessionStorage.getItem("dream-bots-token"))')
        # Native WebKit searches rendered text across opaque child frames without granting parent DOM access.
        found = []
        finder = window.bots_view.get_find_controller()
        handler = finder.connect('found-text', lambda control, matches: found.append(matches))
        searched_at = 0
        def heading_rendered():
            nonlocal searched_at
            if found and found[-1] > 0:
                return True
            if time.monotonic() - searched_at > .2:
                searched_at = time.monotonic()
                finder.search('Native offline report', WebKit2.FindOptions.CASE_INSENSITIVE, 10)
            return False
        wait(heading_rendered, 'WebKit could not find the rendered sandboxed heading')
        finder.search_finish()
        finder.disconnect(handler)
        capture('native-artifact-html-1440.png', panel=preview)
        assert not js('!!window.badArtifact')
        assert not [uri for uri in resources if 'native-blocked-probe' in uri], 'Static preview attempted a network resource'
        facts['static_html_rendered_opaque_and_offline'] = True
        # FindController retains native child-frame focus: return through an actual pointer action.
        button('Close', preview, pointer=True)
        wait(lambda: js(f'!({element(preview)})'), 'HTML preview did not close')
        focus('[aria-label="Search artifacts"]')
        native_key('key', '--clearmodifiers', 'Escape')
        count_artifacts(3)
        button('Grid', library)
        wait(lambda: js('document.querySelector(".bt-artifact-items").dataset.layout') == 'grid', 'Grid view did not activate')
        wide = js('innerWidth')
        window.resize(720, 900)
        capture('native-artifacts-grid-720.png', panel=library, narrower_than=wide)
        button('List', library)
        capture('native-artifacts-list-720.png', panel=library)
        (folder / 'remove-note').touch()
        wait(lambda: (folder / 'note-removed').exists(), 'Temporary file deletion did not finish')
        button('Refresh artifacts', library)
        count_artifacts(2)
        facts['artifact_filters_layout_refresh'] = True
        button('Back to Bots', library)
        wait(lambda: js(f'!({element(library)})'), 'Back to Bots did not close artifacts')
        wait(lambda: js('document.activeElement.dataset.key') == 'side:artifacts', 'Back to Bots did not restore opener focus')
        facts['back_to_bots_focus'] = True
        facts['javascript_errors'] = js('nativeErrors')
        facts['blocked_resource_attempts'] = sum('native-blocked-probe' in uri for uri in resources)
        assert not facts['javascript_errors']
    except BaseException as error:
        facts['error'] = type(error).__name__ + ': ' + str(error)
        with contextlib.suppress(Exception):
            facts['body_excerpt'] = js('document.body.innerText.slice(-1800)')
            facts['events'] = js('nativeEvents')
            capture('native-usage-artifacts-failure.png', verify=False)
        raise
    finally:
        (folder / 'native-facts.json').write_text(json.dumps(facts, indent=2))
        window.bots_address = None
        window.destroy()


if __name__ == '__main__':
    native_driver(sys.argv[2], Path(sys.argv[3]))
else:
    from test_bots_host import setup

    @pytest.mark.skipif(os.environ.get('DREAM_TEST_NATIVE_USAGE_ARTIFACTS') != '1',
                       reason='Explicit private native WebKit usage/artifacts acceptance')
    async def test_real_native_usage_artifacts_previews_download_and_keyboard(setup, tmp_path):
        if not all(shutil.which(name) for name in ('xvfb-run', 'xdotool')):
            pytest.skip('Private Xvfb and xdotool required')
        import io
        from PIL import Image
        folder = tmp_path / 'native-usage-artifacts-evidence'
        folder.mkdir()
        writer = setup.store.create('Writer', '', 'claude')
        artist = setup.store.create('Artist', '', 'grok')
        (writer.work() / 'notes.md').write_text('Output notes')
        image = io.BytesIO()
        Image.new('RGB', (8, 8), 'blue').save(image, format='PNG')
        picture = image.getvalue()
        (artist.work() / 'picture.png').write_bytes(picture)
        setup.store.add_file(writer, 'reference.txt', b'Private reference fixture')
        tokens = dict(requests=3, input_tokens=120, output_tokens=None, cache_read_tokens=0,
                      cache_creation_tokens=None, input_reported_requests=2, input_missing_requests=1,
                      input_partial_requests=1, output_reported_requests=0, output_missing_requests=3)
        payload = {'scope':'observed_request_usage', 'retention':{'max_runs':10000,'pruned_runs':2},
                   'totals':{'runs':2,'statuses':{'completed':1,'interrupted':1},'tokens':tokens,'unknown_runs':1},
                   'groups':[{'bot_id':writer.id,'provider':'claude','model':'fixture-model','runs':2,'tokens':tokens}],
                   'recent':[{'run_id':'fixture','bot_id':writer.id,'provider':'claude','model':'fixture-model',
                              'status':'interrupted','started_at':'2026-10-16T12:00:00Z','tokens':tokens}]}
        calls = []
        def usage():
            calls.append(True)
            if (folder / 'refresh-usage').exists():
                payload['totals']['runs'] = 3
            return payload
        setup.server.usage_provider = usage
        setup.server.resources_store = setup.store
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
            origin = setup.server.url.split('/#')[0].rstrip('/')
            (writer.work() / 'report.html').write_text('<h1>Native offline report</h1><p>Rendered inside the sandbox.</p>'
                '<script>parent.badArtifact=true</script><img src="' + origin + '/native-blocked-probe">')
            with (folder / 'driver.stdout').open('w') as stdout, (folder / 'driver.stderr').open('w') as stderr:
                process = subprocess.Popen(['xvfb-run', '-a', '-s', '-screen 0 1920x1200x24 -nolisten tcp',
                                            '/usr/bin/python3', __file__, '--driver', setup.server.url, str(folder)],
                                           env=environment, cwd=ROOT, stdout=stdout, stderr=stderr, start_new_session=True)
                async with asyncio.timeout(120):
                    while process.poll() is None:
                        if (folder / 'remove-note').exists() and not (folder / 'note-removed').exists():
                            (writer.work() / 'notes.md').unlink()
                            (folder / 'note-removed').touch()
                        await asyncio.sleep(.05)
            assert process.returncode == 0, ((folder / 'driver.stderr').read_text() +
                                           (folder / 'driver.stdout').read_text())[-6000:]
            facts = json.loads((folder / 'native-facts.json').read_text())
            assert all(facts.get(key) for key in ('native_window', 'software_rendering', 'usage_missing_zero_partial_distinct',
                       'usage_keyboard_refresh', 'image_blob_rendered', 'native_save_dialog_download',
                       'static_html_rendered_opaque_and_offline', 'artifact_filters_layout_refresh', 'back_to_bots_focus'))
            assert (folder / 'downloaded-picture.png').read_bytes() == picture
            assert len(calls) == 2
        finally:
            if process is not None and process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
            await setup.server.stop()
