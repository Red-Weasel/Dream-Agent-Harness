"""Pixel capture in a private WebKitGTK window, using the production helper."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import pytest


def driver():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import gi
    gi.require_version('Gtk', '3.0')
    gi.require_version('WebKit2', '4.1')
    from gi.repository import Gtk, GLib, WebKit2
    from types import SimpleNamespace
    from dream.desktop.browser import webview
    from dream.desktop.preview_capture import sync_preview_capture

    output = os.fdopen(os.dup(1), 'w')
    os.dup2(2, 1)
    def reply(**value):
        output.write('@@wk ' + json.dumps(value) + '\n'); output.flush()
    if not Gtk.init_check()[0]:
        reply(error='No private display'); return
    window = Gtk.Window(); window.set_default_size(1200, 850)
    view = webview(local_only=True); window.add(view); window.show_all()
    window.connect('destroy', lambda *_: Gtk.main_quit())
    owner = SimpleNamespace(address_info=None, session_id='s1', workspace_path='', studio=view,
                            workspace=SimpleNamespace(get_visible_child_name=lambda: 'studio'))
    owner._trusted_studio_document = lambda: bool(owner.address_info and view.get_uri() == owner.address_info[0])
    GLib.timeout_add(100, lambda: (sync_preview_capture(owner), True)[1])
    def command(message):
        if message['op'] == 'connect':
            owner.address_info = (message['url'], 'fixture'); owner.workspace_path = message['workspace']
            def loaded(*args):
                if args[1] == WebKit2.LoadEvent.FINISHED:
                    view.run_javascript("document.documentElement.classList.add('dream-native')", None, None, None)
            view.connect('load-changed', loaded); view.load_uri(message['url']); reply(ok=True)
        elif message['op'] == 'eval':
            def done(_view, result, _data):
                try: reply(value=json.loads(view.call_async_javascript_function_finish(result).to_string()))
                except Exception as exc: reply(error=str(exc))
            view.call_async_javascript_function('return JSON.stringify((await (' + message['js'] + ')) ?? null);',
                -1, None, None, None, None, done, None)
        elif message['op'] == 'snapshot':
            def done(_view, result, _data):
                try: view.get_snapshot_finish(result).write_to_png(message['path']); reply(ok=True)
                except Exception as exc: reply(error=str(exc))
            view.get_snapshot(WebKit2.SnapshotRegion.VISIBLE, WebKit2.SnapshotOptions.NONE, None, done, None)
        elif message['op'] == 'quit': reply(ok=True); window.destroy()
    pending = b''
    def readable(*_):
        nonlocal pending
        chunk = os.read(0, 65536)
        if not chunk: Gtk.main_quit(); return False
        pending += chunk
        while b'\n' in pending:
            line, pending = pending.split(b'\n', 1)
            try: command(json.loads(line))
            except Exception as exc: reply(error=str(exc))
        return True
    GLib.io_add_watch(0, GLib.IO_IN | GLib.IO_HUP, readable)
    reply(ready=True); Gtk.main()


if __name__ == '__main__' and sys.argv[1:] == ['--driver']:
    driver(); sys.exit(0)


async def test_actual_native_capture_stages_cropped_png_without_sending(tmp_path, monkeypatch):
    pytest.importorskip('gi'); cairo = pytest.importorskip('cairo')
    if not shutil.which('Xvfb'): pytest.skip('Xvfb unavailable')
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    from test_chat_webkit import WebKit

    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    ws = tmp_path / 'workspace'; ws.mkdir()
    prompts = []
    srv = StudioServer(EventBus(), on_prompt=prompts.append,
        session={'session_id': 's1', 'workspace': str(ws), 'provider': 'test', 'model': 'fixture'})
    url = await srv.start()
    runtime = tempfile.mkdtemp(prefix='dream-markup-native-'); os.chmod(runtime, 0o700)
    log = open(Path(runtime) / 'driver.log', 'wb')
    display = process = None
    read_fd, write_fd = os.pipe()
    try:
        display = subprocess.Popen(['Xvfb', '-displayfd', str(write_fd), '-screen', '0', '1400x1000x24', '-nolisten', 'tcp'],
            pass_fds=(write_fd,), stdout=log, stderr=log)
        os.close(write_fd); write_fd = -1
        number = await asyncio.wait_for(asyncio.to_thread(os.read, read_fd, 32), 10)
        env = dict(os.environ, DISPLAY=':' + number.decode().strip(), GDK_BACKEND='x11', XDG_RUNTIME_DIR=runtime,
            NO_AT_BRIDGE='1', PYTHONDONTWRITEBYTECODE='1')
        process = await asyncio.create_subprocess_exec(sys.executable, str(Path(__file__).resolve()), '--driver',
            env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=log)
        wk = WebKit(process); await wk.answer()
        await wk.call('connect', url=url.replace('/#', '/?companion=1#'), workspace=str(ws))
        await wk.wait("typeof DreamPreviewMarkup !== 'undefined' && window.DREAM_SESSION?.session_id === 's1'")
        # A solid page makes leakage into the crop detectable at every corner.
        await wk.js("(() => { addArtifact('fixture:page','Native capture','html','<!doctype html><style>html,body{margin:0;height:100%;background:rgb(25,90,140)}</style><h1>Exact pixels</h1>');openArtifact('fixture:page',{chat:true});return true;})()")
        await wk.wait('frameReady')
        await asyncio.sleep(.4)
        bounds = await wk.js("(() => {const r=document.getElementById('artbody').getBoundingClientRect();return {width:Math.round(r.width),height:Math.round(r.height)};})()")
        await wk.js("document.getElementById('preview-markup').click()")
        await wk.wait("document.querySelector('.pm-meta')?.textContent.includes('Captured preview')")
        assert await wk.js("document.querySelector('.pm-picture img').naturalWidth > 100")
        await wk.js("(() => {const t=document.querySelector('.pm-notes>textarea');t.value='Native pixels feedback';t.dispatchEvent(new Event('input'));document.querySelector('.pm-add').click();return true;})()")
        await wk.wait("document.querySelectorAll('#attachments .attachment').length === 1")
        assert len(prompts) == 0
        files = list((ws / 'uploads').glob('preview-feedback*.png')); assert len(files) == 1
        shutil.copyfile(files[0], '/tmp/dream324-preview-native-crop.png')
        await wk.call('snapshot', path='/tmp/dream324-preview-native-staged.png')
        surface = cairo.ImageSurface.create_from_png(str(files[0]))
        assert (surface.get_width(), surface.get_height()) == (bounds['width'], bounds['height'])
        pixels = bytes(surface.get_data()); stride = surface.get_stride()
        # The actual preview has rounded corners. Sample inside that radius;
        # the complete crop dimensions above must still match its trusted bounds.
        for x, y in [(16, 16), (surface.get_width()-17, 16), (16, surface.get_height()-17), (surface.get_width()-17, surface.get_height()-17)]:
            assert pixels[y*stride+x*4:y*stride+x*4+3] == bytes([140, 90, 25])
    except BaseException:
        log.flush(); print(Path(log.name).read_text(errors='replace')[-5000:], file=sys.stderr); raise
    finally:
        if process:
            try: await wk.call('quit'); await asyncio.wait_for(process.wait(), 5)
            except Exception: process.kill(); await process.wait()
        if display: display.terminate(); display.wait(timeout=5)
        os.close(read_fd)
        if write_fd >= 0: os.close(write_fd)
        log.close(); shutil.rmtree(runtime, ignore_errors=True); await srv.stop()
