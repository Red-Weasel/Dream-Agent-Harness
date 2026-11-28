#!/usr/bin/env python3
"""Capture actual native Dream pages with isolated, model-free fixture state.

Run with the system Python that provides Gtk, Vte and WebKit:
    xvfb-run -a /usr/bin/python3 scripts/capture_native_ui_review.py

The real window uses autostart=False. Polling is disabled explicitly, Python
subprocess launches are refused, and no owner profile or runtime data is read.
WebKit retains Dream's sandbox. Only its local fixture server is navigated.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = REPO / 'artifacts/dream-ui-review-20261018/native'
DOCUMENT = b'''<!doctype html><html lang="en"><meta charset="utf-8">
<title>Local preview fixture</title><style>
body{background:#101010;color:#f5f5f5;font:17px sans-serif;margin:64px;line-height:1.7}
main{max-width:660px}small{color:#c5c5c5}h1{font-size:36px;font-weight:500}
hr{border:0;border-top:1px solid #383838}a{color:#f0609e}
</style><main><small>LOCAL BROWSER FIXTURE</small><h1>Project preview</h1>
<p>This page is served by the screenshot fixture. The surrounding browser,
address controls and desktop navigation are Dream's shipped components.</p>
<hr><p>No account, model or remote website is connected.</p>
<a href="#details">Preview details</a><p id="details">Private browser session.</p>
</main></html>'''


class FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(DOCUMENT)))
        self.end_headers()
        self.wfile.write(DOCUMENT)

    def log_message(self, *_args):
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--startup-settings', action='store_true', help='Also test the model-free Settings service in a private child.')
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    manifest = {
        'captured_at': datetime.now(timezone.utc).isoformat(),
        'scope': 'Real DreamWindow, Gtk header/sidebar, Vte terminal and Browser widget.',
        'fixture': ('autostart=False; _poll and _poll_engine disabled; only the model-free Settings child may launch.' if args.startup_settings else 'autostart=False; _poll and _poll_engine disabled; Python subprocess launches forbidden.'),
        'data': 'Temporary DREAM_ROOT, DREAM_BOTS_ROOT and XDG directories. No owner state or account.',
        'terminal': 'Static text fed through Vte.Terminal.feed; no shell or agent process.',
        'browser': 'Shipped sandboxed WebKit Browser; HTTP fixture on ephemeral loopback port.',
        'css_sha256': hashlib.sha256((REPO / 'dream/desktop/style.css').read_bytes()).hexdigest(),
        'screenshots': [], 'checks': [], 'errors': [],
        'limitations': ['Fixture evidence, not the owner running window.',
                        'No terminal shell execution, remote browsing, sign-in or inference tested.'],
    }
    try:
        with tempfile.TemporaryDirectory(prefix='dream-native-review-') as temporary:
            fixture = Path(temporary)
            for key, subdir in [('DREAM_ROOT', 'runtime'), ('DREAM_BOTS_ROOT', 'bots'),
                                ('XDG_CACHE_HOME', 'cache'), ('XDG_DATA_HOME', 'data'),
                                ('XDG_CONFIG_HOME', 'config')]:
                os.environ[key] = str(fixture / subdir)
                (fixture / subdir).mkdir()
            workspace = fixture / 'review-workspace'
            workspace.mkdir()
            sys.path.insert(0, str(REPO))
            import gi
            gi.require_version('Gtk', '3.0')
            gi.require_version('Gdk', '3.0')
            from gi.repository import Gdk, GLib, Gtk
            from dream.desktop.window import DreamWindow

            if not Gtk.init_check()[0]:
                raise RuntimeError('No native display. Run under xvfb-run.')
            css = Gtk.CssProvider()
            css.connect('parsing-error', lambda _p, section, error: manifest['errors'].append(
                f'CSS line {section.get_start_line() + 1}: {error}'))
            css.load_from_path(str(REPO / 'dream/desktop/style.css'))
            if manifest['errors']:
                raise RuntimeError('Native stylesheet did not parse cleanly.')
            manifest['checks'].append('Native GTK stylesheet parsed without errors.')

            def drain(seconds=0.25):
                end = time.monotonic() + seconds
                while time.monotonic() < end:
                    while Gtk.events_pending():
                        Gtk.main_iteration_do(False)
                    time.sleep(0.01)

            def wait_for(predicate, timeout=15):
                end = time.monotonic() + timeout
                while not predicate():
                    if time.monotonic() > end:
                        raise TimeoutError('Native browser state did not arrive.')
                    drain(0.05)
                drain()

            import subprocess
            original_popen = subprocess.Popen
            def guarded_popen(command, *positional, **kwargs):
                if args.startup_settings and command[:3] == [str(REPO / '.venv/bin/python'), '-m', 'dream.gui.settings_app']:
                    return original_popen(command, *positional, **kwargs)
                raise RuntimeError('Process launch forbidden in capture fixture')
            with patch.object(DreamWindow, '_poll', return_value=True), \
                 patch.object(DreamWindow, '_poll_engine', return_value=True), \
                 patch('subprocess.Popen', side_effect=guarded_popen):
                win = DreamWindow(str(REPO / '.venv/bin/python') if args.startup_settings else sys.executable, str(workspace), [], autostart=False)
                win.engine_label.set_text('Local model: not connected')
                assert win.child_pid is None and win.bots_runner is None
                server = ThreadingHTTPServer(('127.0.0.1', 0), FixtureHandler)
                server.daemon_threads = True
                threading.Thread(target=server.serve_forever, daemon=True).start()
                address = f'http://127.0.0.1:{server.server_port}/'

                def shortcut(keyval, modifiers):
                    event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
                    event.keyval = keyval
                    event.state = modifiers
                    event.window = win.get_window()
                    assert win.emit('key-press-event', event), 'Native shortcut was not handled'
                    drain()

                def capture(page, state, width, height):
                    win.resize(width, height)
                    drain(0.5)
                    actual = [win.get_allocated_width(), win.get_allocated_height()]
                    name = f'{page}-{state}-{width}.png'
                    pixbuf = Gdk.pixbuf_get_from_window(win.get_window(), 0, 0, *actual)
                    if pixbuf is None:
                        raise RuntimeError('Native capture returned no pixels.')
                    pixbuf.savev(str(output / name), 'png', [], [])
                    manifest['screenshots'].append({'file': name, 'page': page, 'state': state,
                                                    'requested_size': [width, height], 'actual_size': actual})

                def captures():
                    try:
                        win.onboarding.catalog_loaded({'choices': [{'id':'codex','kind':'provider','provider':'codex',
                            'ready':True,'label':'Codex','note':'Installed client detected. Account access is checked on your first message.'}],
                            'provider_choices': []})
                        for size in [(1920,1080),(960,760)]:
                            capture('setup','select-lead-agent',*size)
                        manifest['checks'].append('Real native setup quote and Select Lead-Agent captured, with metadata fixture only.')
                        if args.startup_settings:
                            win.nav_buttons['settings'].clicked()
                            wait_for(lambda: win.settings_address is not None, timeout=18)
                            ready = []
                            def queried(view, result, _):
                                try:
                                    ready.append(view.run_javascript_finish(result).get_js_value().to_boolean())
                                except GLib.Error:
                                    ready.append(False)
                            def settings_ready():
                                win.settings_view.run_javascript("Boolean(window.DreamWorkspace && document.querySelector('#dc-settings-content [data-key]'))", None, queried, None)
                                drain(.1)
                                return any(ready)
                            wait_for(settings_ready, timeout=18)
                            assert win.workspace.get_visible_child_name() == 'startup-settings'
                            assert win.child_pid is None and not win.running and win.address_info is None
                            for size in [(1920,1080),(960,760)]:
                                capture('settings','before-conversation',*size)
                            process = win.settings_process
                            win.nav_buttons['chat'].clicked()
                            assert win.workspace.get_visible_child_name() == 'studio'
                            assert win.studio_stack.get_visible_child_name() == 'welcome'
                            win.nav_buttons['settings'].clicked()
                            assert win.settings_process is process
                            win.nav_buttons['chat'].clicked()
                            manifest['checks'].append('Settings opens before conversation, real WebKit renders preferences, Chat returns to setup, and Settings reuses only its own model-free child.')
                        win.nav_buttons['terminal'].clicked()
                        assert win.workspace.get_visible_child_name() == 'terminal'
                        win.terminal.feed(b'\x1b[38;2;240;96;158mDREAM\x1b[0m  Native terminal review\r\n\r\n'
                                          b'Workspace: review-workspace\r\n'
                                          b'Fixture transcript. No shell or model was started.\r\n\r\n'
                                          b'  Browser preview       ready locally\r\n'
                                          b'  Attachment support    reviewed separately\r\n'
                                          b'  Session processes     not started\r\n\r\n'
                                          b'Use Ctrl+Shift+F to search this transcript.\r\n')
                        win.status('Static terminal fixture. No session process.')
                        for size in [(1440, 960), (960, 760)]:
                            capture('terminal', 'transcript', *size)
                        shortcut(Gdk.KEY_f, Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK)
                        assert win.get_focus() is win.search, 'Terminal search did not receive focus'
                        win.search.set_text('Browser preview')
                        drain()
                        assert win.terminal.get_has_selection(), 'Vte did not select the matching fixture text'
                        manifest['checks'].append('Real Terminal sidebar activation, Ctrl+Shift+F event, search focus and Vte text search passed.')

                        win.nav_buttons['browser'].clicked()
                        win.browser.home()
                        assert win.workspace.get_visible_child_name() == 'browser'
                        for size in [(1440, 960), (960, 760)]:
                            capture('browser', 'home', *size)
                        shortcut(Gdk.KEY_l, Gdk.ModifierType.CONTROL_MASK)
                        assert win.get_focus() is win.browser.address
                        win.browser.address.set_text('file:///not-allowed')
                        win.browser.address.emit('activate')
                        assert win.browser.address.get_style_context().has_class('error')
                        assert win.browser.stack.get_visible_child_name() == 'home'
                        manifest['checks'].append('Ctrl+L event, Browser address focus and invalid file URL refusal passed.')
                        win.browser.address.set_text(address)
                        win.browser.address.emit('activate')
                        wait_for(lambda: win.browser.view.get_title() == 'Local preview fixture')
                        assert win.browser.stack.get_visible_child_name() == 'web'
                        assert not win.browser.address.get_style_context().has_class('error')
                        for size in [(1440, 960), (960, 760)]:
                            capture('browser', 'local-preview', *size)
                        manifest['checks'].append('Browser address activation loaded actual loopback HTML in sandboxed WebKit.')
                        server.shutdown()
                        server.server_close()
                        win.browser.navigate(address + 'unavailable')
                        wait_for(lambda: win.browser.stack.get_visible_child_name() == 'error')
                        for size in [(1440, 960), (960, 760)]:
                            capture('browser', 'connection-error', *size)
                        manifest['checks'].append('Closed local server produced the shipped Browser failure view.')
                        assert win.child_pid is None and win.bots_runner is None
                        manifest['checks'].append('No Dream session or Bots process started.')
                    except Exception as exc:
                        manifest['errors'].append(f'{type(exc).__name__}: {exc}')
                    finally:
                        server.shutdown()
                        server.server_close()
                        settings_child = getattr(win, 'settings_process', None)
                        win.destroy()
                        if settings_child is not None:
                            settings_child.wait(timeout=6)
                            manifest['checks'].append('Window destroy stopped its model-free Settings child.')
                    return False

                GLib.idle_add(captures)
                Gtk.main()
    except Exception as exc:
        manifest['errors'].append(f'{type(exc).__name__}: {exc}')
    (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print(json.dumps(manifest, indent=2))
    return 1 if manifest['errors'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
