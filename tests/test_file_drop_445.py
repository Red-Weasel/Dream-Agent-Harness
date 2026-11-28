"""DREAM-445: a file dragged onto a conversation becomes an attachment.

The owner, 2026-11-14: [feedback]. The web view never gives the page the dragged file, so the window takes the drop
(dream/desktop/file_drop.py). The last test is the real journey on a private Xvfb display, opt-in like the other
native tests: DREAM_TEST_NATIVE_FILE_DROP=1.
"""
import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

PAGE = b"""<!doctype html><meta charset="utf-8"><body style="margin:0">
<textarea id="input" style="width:380px;height:260px"></textarea>
<script>
window.DREAM_SESSION = {workspace: '/fixture/my project', session_id: 'sess-1'};
const adopted = [], lines = [];
function report(){ document.title = JSON.stringify({adopted, lines, textarea: document.getElementById('input').value}); }
const draftAttachments = {ids: () => adopted.map(r => r.id), adopt(records){ adopted.push(...records); report(); }};
function sysline(text, kind){ lines.push([text, kind]); report(); }
report();
</script>"""


def conversation(uploads, status=200, error=None):
    """A stand-in for one conversation's page and upload route that records what it receives."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, kind, body):
            self.send_response(code)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._send(200, 'text/html; charset=utf-8', PAGE)

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', '0')))
            name = parse_qs(urlsplit(self.path).query).get('name', [''])[0]
            uploads.append({'route': urlsplit(self.path).path, 'name': name, 'bytes': len(body),
                            'token': self.headers.get('X-Dream-Token'),
                            'workspace': unquote(self.headers.get('X-Dream-Workspace', '')),
                            'session': unquote(self.headers.get('X-Dream-Session', ''))})
            if status != 200:
                self._send(status, 'application/json', json.dumps({'error': error}).encode())
                return
            self._send(200, 'application/json', json.dumps({
                'id': 'file-1', 'name': name, 'size': len(body), 'path': 'uploads/' + name, 'secret': 'not passed on',
                'workspace': uploads[-1]['workspace'], 'session_id': uploads[-1]['session']}).encode())

    server = HTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f'http://127.0.0.1:{server.server_port}'


def driver(sample):
    """Runs under xvfb-run with the desktop Python: drag `sample` from a GTK source onto Dream's Studio view."""
    import gi
    gi.require_version('Gtk', '3.0')
    gi.require_version('Gdk', '3.0')
    gi.require_version('WebKit2', '4.1')
    from gi.repository import Gdk, GLib, Gtk
    from dream.desktop import file_drop
    from dream.desktop.browser import webview

    uploads = []
    _server, base = conversation(uploads)
    window = Gtk.Window(title='file-drop')
    window.set_default_size(800, 300)
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
    source = Gtk.Button(label='FILE')
    source.set_size_request(380, 300)
    source.drag_source_set(Gdk.ModifierType.BUTTON1_MASK, [], Gdk.DragAction.COPY)
    source.drag_source_add_uri_targets()
    source.connect('drag-data-get', lambda _w, _c, data, _i, _t: data.set_uris([GLib.filename_to_uri(sample, None)]))
    view = webview(local_only=True)
    view.set_size_request(400, 300)
    file_drop.watch(view, lambda _view: (base, 'tok'))
    box.pack_start(source, False, False, 0)
    box.pack_start(view, True, True, 0)
    window.add(box)
    state = {'title': '{}'}
    view.connect('notify::title', lambda v, _p: state.__setitem__('title', v.get_title() or state['title']))
    view.load_uri(base + '/#token=tok')
    window.show_all()
    window.move(0, 0)

    def drag():
        def run(*args):
            subprocess.run(['xdotool', *args], check=False)
        run('mousemove', '190', '150')
        run('mousedown', '1')
        for x in range(200, 620, 30):
            run('mousemove', str(x), '150')
            subprocess.run(['sleep', '0.05'])
        run('mousemove', '600', '120')
        subprocess.run(['sleep', '0.3'])
        run('mousemove', '601', '121')
        subprocess.run(['sleep', '0.3'])
        run('mouseup', '1')

    def finish():
        print('RESULT ' + json.dumps({'uploads': uploads, 'page': json.loads(state['title'])}))
        Gtk.main_quit()
        return False

    GLib.timeout_add(2500, lambda: threading.Thread(target=drag, daemon=True).start() and False)
    GLib.timeout_add(9000, finish)
    Gtk.main()


if __name__ == '__main__' and sys.argv[1:2] == ['--driver']:
    driver(sys.argv[2])
    sys.exit(0)


import pytest  # noqa: E402

from dream.desktop import file_drop  # noqa: E402


def test_local_paths_keeps_regular_local_files_only(tmp_path):
    picture = tmp_path / 'my shot.png'
    picture.write_bytes(b'png')
    (tmp_path / 'folder').mkdir()
    uris = [picture.as_uri(), picture.as_uri(), (tmp_path / 'folder').as_uri(), (tmp_path / 'gone.png').as_uri(),
            'https://example.com/a.png', 'file://other-host/etc/hosts', 'not a uri']
    assert file_drop.local_paths(uris) == [picture]
    assert file_drop.local_paths(None) == []


def test_upload_goes_through_the_conversations_own_route(tmp_path):
    uploads = []
    server, base = conversation(uploads)
    try:
        picture = tmp_path / 'my shot (1).png'
        picture.write_bytes(b'x' * 70)
        record = file_drop.upload(base, 'tok', {'workspace': '/fixture/my project', 'session_id': 'sess-1'}, picture)
    finally:
        server.shutdown()
    assert uploads == [{'route': '/api/upload', 'name': 'my shot (1).png', 'bytes': 70, 'token': 'tok',
                        'workspace': '/fixture/my project', 'session': 'sess-1'}]
    assert record == {'id': 'file-1', 'name': 'my shot (1).png', 'size': 70, 'path': 'uploads/my shot (1).png',
                      'workspace': '/fixture/my project', 'session_id': 'sess-1'}


def test_upload_failures_say_which_file_and_why(tmp_path, monkeypatch):
    uploads = []
    server, base = conversation(uploads, status=413, error='File exceeds the 25 MiB upload limit.')
    picture = tmp_path / 'big.png'
    picture.write_bytes(b'x')
    identity = {'workspace': '/w', 'session_id': 's'}
    try:
        with pytest.raises(ValueError, match='big.png: File exceeds the 25 MiB upload limit.'):
            file_drop.upload(base, 'tok', identity, picture)
    finally:
        server.shutdown()
    monkeypatch.setattr(file_drop, 'MAX_BYTES', 0)
    with pytest.raises(ValueError, match='big.png is over 25 MiB'):
        file_drop.upload(base, 'tok', identity, picture)
    assert len(uploads) == 1            # the oversized file was never sent


@pytest.mark.skipif(os.environ.get('DREAM_TEST_NATIVE_FILE_DROP') != '1',
                    reason='Set DREAM_TEST_NATIVE_FILE_DROP=1 for the real drag on a private Xvfb display')
def test_dragged_file_is_uploaded_and_adopted_and_nothing_is_typed(tmp_path):
    if not all(shutil.which(name) for name in ('xvfb-run', 'xdotool')) or not Path('/usr/bin/python3').exists():
        pytest.skip('Private Xvfb, xdotool and the desktop Python are required')
    sample = tmp_path / 'dropped shot.png'
    sample.write_bytes(b'p' * 123)
    env = {**os.environ, 'PYTHONPATH': str(Path(__file__).parents[1])}
    done = subprocess.run(['xvfb-run', '-a', '-s', '-screen 0 1280x800x24 -nolisten tcp', '/usr/bin/python3',
                           __file__, '--driver', str(sample)], capture_output=True, text=True, timeout=90, env=env)
    line = next((x for x in done.stdout.splitlines() if x.startswith('RESULT ')), None)
    assert line, done.stdout[-2000:] + done.stderr[-2000:]
    result = json.loads(line[7:])
    assert result['uploads'] == [{'route': '/api/upload', 'name': 'dropped shot.png', 'bytes': 123, 'token': 'tok',
                                  'workspace': '/fixture/my project', 'session': 'sess-1'}]
    assert [r['path'] for r in result['page']['adopted']] == ['uploads/dropped shot.png']
    assert result['page']['textarea'] == '' and result['page']['lines'] == []


from test_workspace_drafts_425 import drafts as _drafts  # noqa: E402

drafts = _drafts


async def test_page_refuses_a_hidden_file_link_instead_of_typing_its_location(drafts):
    """A window that has not been restarted still reaches the page: the drop is refused, never typed in."""
    create, state, calls, errors = drafts
    page = await create()
    seen = await page.evaluate("""() => {
        const drop = transfer => { const event = new DragEvent('drop', {dataTransfer: transfer, bubbles: true, cancelable: true});
                                   document.getElementById('input').dispatchEvent(event); return event.defaultPrevented; };
        const hidden = new DataTransfer(); hidden.setData('text/uri-list', '');
        const link = new DataTransfer(); link.setData('text/uri-list', 'https://example.com/');
        return [Array.from(hidden.types), drop(hidden), drop(link)];
    }""")
    assert seen == [['text/uri-list'], True, False]
    assert not errors
