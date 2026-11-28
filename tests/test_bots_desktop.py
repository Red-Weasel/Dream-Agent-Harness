"""The Bots view in the desktop window (DREAM-300, task A6): the sidebar row and its needs-you dot, the runner this
window starts or attaches to, the page loaded with the token in the fragment, and what closing the window stops.

Run with the system Python for GI, no display (the pattern of tests/test_native_workflow_qualification.py: the
window's methods are driven on a Mock, so no window opens and no process starts):

    env -u DISPLAY -u WAYLAND_DISPLAY /usr/bin/python3 -m unittest tests/test_bots_desktop.py

Under pytest's venv, which has no GI, the module skips. The last test opens the real window on a private Xvfb
display in a driver process (never the owner's screen) and skips when Xvfb or xdotool is not installed.
"""
import http.server
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    from dream.desktop import window as desktop
    from dream.desktop.window import DreamWindow
except ModuleNotFoundError as exc:
    if exc.name != 'gi':
        raise
    DreamWindow = desktop = None

# A runner's discovery file, as dream/bots/runner.py writes it (0600; the token in the fragment).
LIVE = {'url': 'http://127.0.0.1:4321/#token=abc', 'pid': os.getpid(), 'version': 1}
NOT_STARTED = 'Bots did not start. Retry, or run `dream bots host` in a terminal.'


def window_mock(**attrs):
    """A DreamWindow stand-in with the bots attributes a fresh window has: no runner, no address, no poll."""
    window = Mock(stopped=False, bots_runner=None, bots_started_by_us=False, bots_address=None, bots_timer=0,
                  bots_polling=False, bots_deadline=float('inf'), settings_timer=0, settings_process=None)
    # The waiting screen is real, so a test sees what the owner would: the message, the child, Retry.
    window._bots_waiting = lambda text: DreamWindow._bots_waiting(window, text)
    window._account_popups = set()        # as a fresh window has (the sign-in popups `_destroy` closes)
    for key, value in attrs.items():
        setattr(window, key, value)
    return window


@unittest.skipIf(DreamWindow is None, 'System Python with GTK GI is required')
class BotsView(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory(prefix='dream-bots-desktop-')
        self.addCleanup(root.cleanup)
        self.discovery = Path(root.name) / '.runner.json'
        self.session = Path(root.name) / 'session.json'

    def live_runner(self, **fields):
        self.discovery.write_text(json.dumps({**LIVE, **fields}))
        self.discovery.chmod(0o600)

    def test_signin_external_policy_blocks_remote_loading_and_nonhttps(self):
        window = window_mock(bots_address=('http://127.0.0.1:4321', 'abc'))
        view = Mock(**{'get_uri.return_value': 'http://127.0.0.1:4321/?companion=1'})
        for uri, gesture, opens, ignored in [
                ('https://auth.example.test/authorize?state=fixture', True, True, True),
                ('https://auth.example.test/authorize', False, False, True),
                ('https://user:secret@auth.example.test/authorize', True, False, True),
                ('javascript:alert(1)', True, False, True),
                ('file:///tmp/private', True, False, True),
                ('http://127.0.0.1:4321/?companion=1', False, False, False)]:
            with self.subTest(uri=uri, gesture=gesture):
                window._open_in_default_browser.reset_mock()
                action = Mock(**{'get_request.return_value.get_uri.return_value': uri,
                                 'is_user_gesture.return_value': gesture})
                decision = Mock(**{'get_navigation_action.return_value': action})
                result = DreamWindow._bots_policy(window, view, decision, desktop.WebKit2.PolicyDecisionType.NAVIGATION_ACTION)
                self.assertEqual(result, ignored)
                self.assertEqual(decision.ignore.called, ignored)
                self.assertEqual(window._open_in_default_browser.called, opens)
        action = Mock(**{'get_request.return_value.get_uri.return_value': 'about:blank',
                         'is_user_gesture.return_value': True})
        decision = Mock(**{'get_navigation_action.return_value': action})
        self.assertFalse(DreamWindow._bots_policy(window, view, decision, desktop.WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION))
        decision.ignore.assert_not_called()

    def test_signin_reserved_popup_hands_off_once_and_never_loads_oauth(self):
        window = window_mock(bots_address=('http://127.0.0.1:4321', 'abc'), _bots_popups=set())
        view = Mock(**{'get_uri.return_value': 'http://127.0.0.1:4321/?companion=1'})
        action = Mock(**{'get_request.return_value.get_uri.return_value': 'about:blank',
                         'is_user_gesture.return_value': True})
        popup = Mock()
        with patch.object(desktop.WebKit2.WebView, 'new_with_related_view', return_value=popup), \
                patch.object(desktop.GLib, 'timeout_add_seconds'), \
                patch.object(desktop.GLib, 'idle_add', side_effect=lambda fn: fn()):
            self.assertIs(DreamWindow._bots_popup(window, view, action), popup)
            policy = next(c.args[1] for c in popup.connect.call_args_list if c.args[0] == 'decide-policy')
            uri = 'https://auth.example.test/authorize?state=fixture'
            decision = Mock(**{'get_navigation_action.return_value.get_request.return_value.get_uri.return_value': uri})
            self.assertTrue(policy(popup, decision, desktop.WebKit2.PolicyDecisionType.NAVIGATION_ACTION))
            decision.ignore.assert_called_once_with()
            window._open_in_default_browser.assert_called_once_with(uri)
            popup.destroy.assert_called_once_with()
            popup.load_uri.assert_not_called()
            self.assertFalse(window._bots_popups)
            policy(popup, decision, desktop.WebKit2.PolicyDecisionType.NAVIGATION_ACTION)
            self.assertEqual(window._open_in_default_browser.call_count, 1)
        action.is_user_gesture.return_value = False
        self.assertIsNone(DreamWindow._bots_popup(window, view, action))

    def test_static_artifact_srcdoc_requires_trusted_bots_view_and_exact_uri(self):
        for address, current, uri, new_window, allowed in [
                (LIVE['url'].split('/#')[0], 'http://127.0.0.1:4321/?companion=1', 'about:srcdoc', False, True),
                ('http://127.0.0.1:4321', 'https://foreign.invalid/', 'about:srcdoc', False, False),
                (None, 'http://127.0.0.1:4321/', 'about:srcdoc', False, False),
                ('http://127.0.0.1:4321', 'http://127.0.0.1:4321/', 'about:config', False, False),
                ('http://127.0.0.1:4321', 'http://127.0.0.1:4321/', 'about:srcdoc?target=foreign', False, False),
                ('http://127.0.0.1:4321', 'http://127.0.0.1:4321/', 'about:srcdoc', True, False),
                ('http://127.0.0.1:4321', 'http://127.0.0.1:4321/', 'javascript:alert(1)', False, False),
                ('http://127.0.0.1:4321', 'http://127.0.0.1:4321/', 'file:///tmp/private', False, False)]:
            with self.subTest(uri=uri, current=current, new_window=new_window):
                window = window_mock(bots_address=(address, 'fixture') if address else None)
                view = Mock(**{'get_uri.return_value': current})
                action = Mock(**{'get_request.return_value.get_uri.return_value': uri,
                                 'is_user_gesture.return_value': False})
                decision = Mock(**{'get_navigation_action.return_value': action})
                kind = (desktop.WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION if new_window
                        else desktop.WebKit2.PolicyDecisionType.NAVIGATION_ACTION)
                self.assertEqual(DreamWindow._bots_policy(window, view, decision, kind), not allowed)
                self.assertEqual(decision.ignore.called, not allowed)
                window._open_in_default_browser.assert_not_called()
    def test_native_download_waits_for_save_and_cancel_writes_nothing(self):
        for answer, saved in [(desktop.Gtk.ResponseType.ACCEPT, True), (desktop.Gtk.ResponseType.CANCEL, False)]:
            with self.subTest(saved=saved):
                chooser = Mock(**{'get_filename.return_value': '/tmp/dream-download-fixture.txt'})
                download = Mock()
                with patch.object(desktop.Gtk, 'FileChooserDialog', return_value=chooser):
                    self.assertTrue(DreamWindow._bots_destination(window_mock(), download, '../../folder\\report\n.txt'))
                chooser.set_current_name.assert_called_once_with('report.txt')
                download.set_destination.assert_not_called()
                chooser.run.assert_not_called()
                handler = chooser.connect.call_args.args[1]
                handler(chooser, answer)
                if saved:
                    download.set_destination.assert_called_once_with('file:///tmp/dream-download-fixture.txt')
                    download.cancel.assert_not_called()
                else:
                    download.set_destination.assert_not_called()
                    download.cancel.assert_called_once_with()
                chooser.destroy.assert_called_once_with()

    def test_navigate_bots_shows_the_stack_child(self):
        window = window_mock()
        self.assertTrue(DreamWindow.navigate(window, 'bots'))
        window.workspace.set_visible_child_name.assert_called_once_with('bots')
        window._highlight_navigation.assert_called_once_with('bots')
        window.bots_view.grab_focus.assert_called_once_with()
        window._close_model_loader.assert_called_once_with()
        window.start_terminal.assert_not_called()
        window.launch_selection.assert_not_called()
        window._dispatch_view.assert_not_called()
        self.assertFalse(DreamWindow.navigate(window_mock(), 'nowhere'))

    def test_discover_loads_the_page_with_companion_and_token(self):
        self.live_runner()
        window = window_mock(bots_discovery=self.discovery)
        with patch.object(desktop.GLib, 'timeout_add_seconds', Mock(return_value=11)) as timeout, \
                patch.object(desktop, '_note') as note:
            self.assertFalse(DreamWindow._bots_discover(window))
        window.bots_view.load_uri.assert_called_once_with('http://127.0.0.1:4321/?companion=1#token=abc')
        window.bots_stack.set_visible_child_name.assert_called_once_with('web')
        self.assertEqual(window.bots_address, ('http://127.0.0.1:4321', 'abc'))
        timeout.assert_called_once_with(desktop.BOTS_POLL_S, window._bots_poll)
        self.assertEqual(window.bots_timer, 11)
        # The token goes to the view and nowhere else: not the status bar, not the journal.
        window.status.assert_not_called()
        note.assert_not_called()

    def test_discover_waits_for_a_live_runner_and_gives_up_in_time(self):
        window = window_mock(bots_discovery=self.discovery)
        self.assertTrue(DreamWindow._bots_discover(window))           # no file yet: keep looking
        gone = subprocess.Popen([sys.executable, '-c', 'pass'])
        gone.wait()
        self.live_runner(pid=gone.pid)
        self.assertTrue(DreamWindow._bots_discover(window))           # a file left by a runner that has gone
        self.live_runner(url='http://example.com:4321/#token=abc')
        self.assertTrue(DreamWindow._bots_discover(window))           # not a loopback address
        window.bots_view.load_uri.assert_not_called()
        window.bots_stack.set_visible_child_name.assert_not_called()
        window.bots_deadline = time.monotonic() - 1
        self.assertFalse(DreamWindow._bots_discover(window))
        window.bots_message.set_text.assert_called_once_with(NOT_STARTED)
        window.bots_stack.set_visible_child_name.assert_called_once_with('waiting')
        window.bots_retry.set_sensitive.assert_called_once_with(True)
        # A runner of ours that failed to start says so at once; one that left with 0 found another runner's
        # lock, and that runner's file is the next thing to find.
        for status, expected in ((1, False), (0, True), (None, True)):
            with self.subTest(exit_status=status):
                window = window_mock(bots_discovery=self.discovery, bots_started_by_us=True,
                                     bots_runner=Mock(**{'poll.return_value': status}))
                self.discovery.unlink(missing_ok=True)
                self.assertEqual(DreamWindow._bots_discover(window), expected)
        window = window_mock(bots_discovery=self.discovery, stopped=True)
        self.assertFalse(DreamWindow._bots_discover(window))

    def test_attach_instead_of_second_runner(self):
        self.live_runner()
        window = window_mock(bots_discovery=self.discovery)
        with patch.object(desktop.subprocess, 'Popen') as popen, \
                patch.object(desktop.GLib, 'timeout_add', Mock(return_value=5)) as timeout:
            DreamWindow._start_bots_runner(window)
        popen.assert_not_called()
        self.assertFalse(window.bots_started_by_us)
        timeout.assert_called_once_with(500, window._bots_discover)
        window.bots_retry.set_sensitive.assert_called_once_with(False)
        window.bots_message.set_text.assert_called_once_with('Starting Bots…')
        # Retry while the runner this window started is still there starts no second one, and it stays ours.
        self.discovery.unlink()
        window = window_mock(bots_discovery=self.discovery, bots_runner=Mock(**{'poll.return_value': None}))
        with patch.object(desktop.subprocess, 'Popen') as popen, patch.object(desktop.GLib, 'timeout_add'):
            DreamWindow._start_bots_runner(window)
        popen.assert_not_called()
        self.assertTrue(window.bots_started_by_us)

    def test_start_runner_command_and_env(self):
        window = window_mock(bots_discovery=self.discovery, python='/opt/dream/bin/python', discovery=self.session)
        window.child_env = lambda: DreamWindow.child_env(window)
        window._bots_env = lambda: DreamWindow._bots_env(window)
        with patch.object(desktop.subprocess, 'Popen') as popen, \
                patch.object(desktop.GLib, 'timeout_add', Mock(return_value=5)) as timeout:
            DreamWindow._start_bots_runner(window)
        popen.assert_called_once()
        args, kwargs = popen.call_args
        self.assertEqual(args[0], ['/opt/dream/bin/python', '-m', 'dream', 'bots', 'host', '--parent', str(os.getpid())])
        self.assertTrue(kwargs['start_new_session'])
        self.assertIs(kwargs['stdin'], subprocess.DEVNULL)
        self.assertIs(kwargs['stdout'], subprocess.DEVNULL)
        self.assertIsNone(kwargs.get('stderr'))                         # the journal
        env = kwargs['env']
        self.assertNotIn('DREAM_DESKTOP_SESSION_FILE', env)
        self.assertNotIn('DREAM_GUI', env)
        self.assertIn(str(ROOT), env['PYTHONPATH'].split(os.pathsep))
        self.assertTrue(window.bots_started_by_us)
        self.assertIs(window.bots_runner, popen.return_value)
        timeout.assert_called_once_with(500, window._bots_discover)
        # A session's own environment keeps both keys.
        self.assertEqual(window.child_env()['DREAM_GUI'], '1')
        self.assertEqual(window.child_env()['DREAM_DESKTOP_SESSION_FILE'], str(self.session))
        # A Python that cannot run: the waiting screen says so, nothing is polled.
        window = window_mock(bots_discovery=self.discovery, python='/nonexistent/python', discovery=self.session)
        window._bots_env = lambda: {}
        with patch.object(desktop.GLib, 'timeout_add') as timeout:
            DreamWindow._start_bots_runner(window)
        timeout.assert_not_called()
        self.assertIsNone(window.bots_runner)
        self.assertFalse(window.bots_started_by_us)
        text = window.bots_message.set_text.call_args.args[0]
        self.assertTrue(text.startswith('Bots did not start: ') and text.endswith(
            '. Retry, or run `dream bots host` in a terminal.'), text)
        window.bots_stack.set_visible_child_name.assert_called_once_with('waiting')

    def test_poll_asks_the_runner_for_the_brief_state_with_the_token(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get('X-Dream-Token')))
                body = json.dumps({'needs': 1, 'bots': 2, 'running': 1}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f'http://127.0.0.1:{server.server_port}'
        delivered, results = threading.Event(), []

        def idle_add(callback, *args):
            results.append((callback, args))
            delivered.set()
            return 1

        window = window_mock(bots_address=(base, 'abc'))
        # Never through the owner's proxy: with one configured, the loopback request still arrives.
        with patch.object(desktop.GLib, 'idle_add', idle_add), \
                patch.dict(os.environ, {'http_proxy': 'http://127.0.0.1:9/', 'HTTP_PROXY': 'http://127.0.0.1:9/'}):
            self.assertTrue(DreamWindow._bots_poll(window))
            self.assertTrue(window.bots_polling)
            self.assertTrue(DreamWindow._bots_poll(window))             # one request at a time
            self.assertTrue(delivered.wait(5))
        self.assertEqual(seen, [('/api/state?brief=1', 'abc')])
        self.assertEqual(results, [(window._bots_polled, ({'needs': 1, 'bots': 2, 'running': 1},))])
        # The runner gone: None reaches _bots_polled.
        server.shutdown()
        server.server_close()
        delivered.clear()
        window.bots_polling = False
        with patch.object(desktop.GLib, 'idle_add', idle_add):
            self.assertTrue(DreamWindow._bots_poll(window))
            self.assertTrue(delivered.wait(5))
        self.assertEqual(results[-1], (window._bots_polled, (None,)))
        # No address, or a closed window: the poll ends.
        self.assertFalse(DreamWindow._bots_poll(window_mock(bots_timer=3)))
        window = window_mock(bots_address=(base, 'abc'), stopped=True, bots_timer=3)
        self.assertFalse(DreamWindow._bots_poll(window))
        self.assertEqual(window.bots_timer, 0)

    def test_successful_brief_passes_notices_and_window_focus(self):
        tracker = Mock()
        window = window_mock(_bots_notifications=tracker, is_active=Mock(return_value=False))
        notices = [{'id': 'fixture-notice', 'kind': 'done', 'name': 'Scout'}]
        DreamWindow._bots_polled(window, {'needs': 0, 'notifications': notices})
        tracker.update.assert_called_once_with(notices, focused=False)
        tracker.reset_mock()
        window.is_active.return_value = True
        DreamWindow._bots_polled(window, {'needs': 1, 'notifications': notices})
        tracker.update.assert_called_once_with(notices, focused=True)

    def test_polled_toggles_the_dot(self):
        window = window_mock(bots_address=('http://127.0.0.1:4321', 'abc'), bots_timer=9, bots_polling=True)
        self.assertFalse(DreamWindow._bots_polled(window, {'needs': 2, 'bots': 3, 'running': 1}))
        window.bots_dot.show.assert_called_once_with()
        self.assertFalse(window.bots_polling)
        DreamWindow._bots_polled(window, {'needs': 0, 'bots': 3, 'running': 0})
        window.bots_dot.hide.assert_called_once_with()
        DreamWindow._bots_polled(window, {'bots': 3})
        self.assertEqual(window.bots_dot.hide.call_count, 2)
        window.bots_stack.set_visible_child_name.assert_not_called()
        window.bots_message.set_text.assert_not_called()
        with patch.object(desktop.GLib, 'source_remove') as source_remove:
            self.assertFalse(DreamWindow._bots_polled(window, None))
        source_remove.assert_called_once_with(9)
        self.assertEqual(window.bots_timer, 0)
        self.assertIsNone(window.bots_address)
        window.bots_stack.set_visible_child_name.assert_called_once_with('waiting')
        window.bots_message.set_text.assert_called_once_with('Bots stopped. Retry.')
        window.bots_retry.set_sensitive.assert_called_once_with(True)
        self.assertEqual(window.bots_dot.hide.call_count, 3)
        window.status.assert_not_called()

    def test_destroy_terms_only_our_runner(self):
        for started_by_us, running, expected in ((True, True, True), (False, True, False), (True, False, False)):
            with self.subTest(started_by_us=started_by_us, running=running):
                runner = Mock(**{'poll.return_value': None if running else 0})
                window = window_mock(bots_started_by_us=started_by_us, bots_runner=runner, bots_timer=4,
                                     timer=0, engine_timer=0, studio_hang=0, engine_loader=None, login=None)
                with patch.object(desktop.Gtk, 'main_quit') as main_quit, \
                        patch.object(desktop.GLib, 'source_remove') as source_remove:
                    DreamWindow._destroy(window)
                if expected:
                    runner.send_signal.assert_called_once_with(signal.SIGTERM)
                else:
                    runner.send_signal.assert_not_called()
                runner.wait.assert_not_called()
                runner.kill.assert_not_called()
                source_remove.assert_called_once_with(4)                 # the brief poll stops
                self.assertTrue(window.stopped)
                window.private.cleanup.assert_called_once_with()
                main_quit.assert_called_once_with()

    def test_the_dot_style_parses(self):
        from gi.repository import Gtk
        errors = []
        provider = Gtk.CssProvider()
        provider.connect('parsing-error', lambda _p, section, error: errors.append((section.get_start_line() + 1, error.message)))
        provider.load_from_path(str(ROOT / 'dream' / 'desktop' / 'style.css'))
        self.assertEqual(errors, [])
        self.assertIn('box.nav-dot {', provider.to_string())


# --- the real window on a private display -------------------------------------------------------------------------

def recording_popen():
    """A subprocess.Popen stand-in for the driver: it records each command, and the process it returns is running
    (poll() None) until the window signals it."""
    popen = Mock()
    popen.processes = []                 # DREAM-693: one stand-in per process, so a signal names its target

    def spawn(*args, **kwargs):
        process = Mock()
        process.poll.return_value = None
        process.command = list(args[0])
        popen.processes.append(process)
        return process
    popen.side_effect = spawn
    return popen


def signals(popen):
    """Which signals the Bots runner got, how many any other process got, and whether the runner was waited for."""
    runner = ['-m', 'dream', 'bots', 'host']
    runners = [process for process in popen.processes if process.command[1:5] == runner]
    others = [process for process in popen.processes if process.command[1:5] != runner]
    return ([int(call.args[0]) for process in runners for call in process.send_signal.call_args_list],
            sum(len(process.send_signal.call_args_list) for process in others),
            any(process.wait.called or process.kill.called for process in runners))


def started(popen):
    """What the window started, from the recording: the Bots runners, and everything else."""
    commands = [list(call.args[0]) for call in popen.call_args_list]
    runner = ['-m', 'dream', 'bots', 'host']
    return [c for c in commands if c[1:5] == runner], [c for c in commands if c[1:5] != runner]


def driver():
    """Opens the real window on the display the environment names and prints what the Bots view looks like, what
    Retry and the production autostart start, and what closing the window signals."""
    import gi
    gi.require_version('Gtk', '3.0')
    from gi.repository import Gtk
    if not Gtk.init_check()[0]:
        print(json.dumps({'error': 'no display'}))
        return 3
    from dream.desktop import engine_controls
    engine_controls.served_model = lambda *a, **k: None         # the owner's engine is never asked
    from dream.desktop import window as desktop_module
    desktop_module.Gtk.main_quit = lambda: None                 # the window is destroyed without a main loop
    desktop_module.Onboarding.load_catalog = lambda self: None  # the autostart window's idle: no engine listing
    # The window's own X11 helper (DREAM-456) is a process too; it has its own tests (test_window_not_killed_456).
    # Off here, as in test_desktop_toolbar.py, so every process counted below is a Bots runner.
    desktop_module.DreamWindow._opt_out_of_desktop_ping = lambda self: False
    real_popen = subprocess.Popen
    popen = desktop_module.subprocess.Popen = recording_popen()

    def drain():
        for _ in range(20):
            while Gtk.events_pending():
                Gtk.main_iteration_do(False)

    def screen(window):
        return (window.bots_stack.get_visible_child_name(), window.bots_message.get_text(),
                window.bots_retry.get_sensitive())

    workspace = tempfile.mkdtemp(prefix='dream-bots-ws-', dir=os.environ.get('XDG_RUNTIME_DIR'))   # removed with the display
    native_events = []
    original_popup = desktop_module.DreamWindow._bots_popup
    def observed_popup(self, view, action):
        native_events.append([action.get_request().get_uri(), action.is_user_gesture(), view.get_uri()])
        return original_popup(self, view, action)
    desktop_module.DreamWindow._bots_popup = observed_popup
    native_policies, native_downloads = [], []
    original_policy = desktop_module.DreamWindow._bots_policy
    def observed_policy(self, view, decision, kind):
        if kind != desktop_module.WebKit2.PolicyDecisionType.RESPONSE:
            native_policies.append([str(kind), decision.get_navigation_action().get_request().get_uri(), self.bots_address])
        return original_policy(self, view, decision, kind)
    desktop_module.DreamWindow._bots_policy = observed_policy
    original_download = desktop_module.DreamWindow._bots_download
    def observed_download(self, context, download):
        native_downloads.append(download.get_request().get_uri())
        return original_download(self, context, download)
    desktop_module.DreamWindow._bots_download = observed_download
    window = desktop_module.DreamWindow(sys.executable, workspace, [], autostart=False)
    drain()
    facts = {'pid': os.getpid(), 'python': sys.executable,
             'children': [window.workspace.child_get_property(child, 'name') for child in window.workspace.get_children()],
             'title': window.workspace.child_get_property(window.bots_stack, 'title'),
             'rows': list(window.nav_buttons),
             'accessible': window.nav_buttons['bots'].get_accessible().get_name(),
             'waiting': window.bots_stack.get_visible_child_name(),
             'message': window.bots_message.get_text(),
             'retry': window.bots_retry.get_label(),
             'dot_hidden': not window.bots_dot.get_visible(),
             'dot_in_row': window.bots_dot.get_parent() is window.nav_buttons['bots'].get_child(),
             'dot_class': window.bots_dot.get_style_context().has_class('nav-dot'),
             'popen_calls': popen.call_count}
    # Actual WebKit document + native Return key: this exercises a genuine user-gesture create signal.
    window.bots_address = ('http://127.0.0.1:4321', 'fixture')
    loaded = []
    window.bots_view.connect('load-changed', lambda _, event: loaded.append(True) if event == desktop_module.WebKit2.LoadEvent.FINISHED else None)
    fixture_html = """<button id="signin">Sign in</button><button id="download">Download</button><img id="preview" alt="Fixture raster preview">
      <script>
      window.onerror=(message)=>{window.fixtureError=message};
      document.getElementById('signin').onclick=()=>{window.clicked=true;const w=window.open('about:blank','_blank');if(w){w.opener=null;setTimeout(()=>w.location.replace('https://auth.example.test/native-fixture'),10)}};
      document.getElementById('download').onclick=async()=>{window.downloadClicked=true;const response=await fetch('/file',{headers:{'X-Dream-Token':'fixture'}});const a=document.createElement('a');a.href=URL.createObjectURL(await response.blob());window.fixtureBlob=a.href;a.download='report.txt';document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(a.href),60000)};
      const bytes=Uint8Array.from(atob('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aL1sAAAAASUVORK5CYII='),c=>c.charCodeAt(0));
      document.getElementById('preview').src=URL.createObjectURL(new Blob([bytes],{type:'image/png'}));
      </script>""".encode()
    file_requests = []
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == '/file':
                file_requests.append(self.headers.get('X-Dream-Token'))
                self.send_response(200 if self.headers.get('X-Dream-Token') == 'fixture' else 401)
                self.end_headers()
                self.wfile.write(b'native download fixture')
                return
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            self.wfile.write(fixture_html)
        def log_message(self, *_):
            pass
    server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = 'http://127.0.0.1:' + str(server.server_port)
    window.bots_address = (base, 'fixture')
    window.bots_view.load_uri(base + '/')
    window.bots_stack.set_visible_child_name('web')
    window.navigate('bots')
    window.bots_view.grab_focus()
    opened = []
    window._open_in_default_browser = opened.append

    def wait_for(condition):
        end = time.monotonic() + 8
        while not condition() and time.monotonic() < end:
            drain()
            time.sleep(0.01)
        return bool(condition())

    def press_button(identifier):
        window.bots_view.grab_focus()
        focused = []
        def done(view, result, _):
            view.run_javascript_finish(result)
            focused.append(True)
        window.bots_view.run_javascript("document.getElementById('" + identifier + "').focus()", None, done, None)
        if not wait_for(lambda: focused):
            return False
        from gi.repository import GdkX11
        xid = GdkX11.X11Window.get_xid(window.get_window())
        process = real_popen(['xdotool', 'windowfocus', '--sync', str(xid), 'key', '--clearmodifiers', 'Return'], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        return process.wait(timeout=5) == 0

    facts['signin_document_loaded'] = wait_for(lambda: loaded)
    facts['signin_document_uri'] = window.bots_view.get_uri()
    facts['signin_native_key_sent'] = press_button('signin')
    wait_for(lambda: opened)
    facts['signin_external_handoff'] = opened
    facts['signin_native_events'] = native_events
    facts['signin_popup_closed'] = not window._bots_popups
    destination = Path(workspace) / 'native-download.txt'
    chooser = Mock(**{'get_filename.return_value': str(destination)})
    def show_chooser():
        callback = next(call.args[1] for call in chooser.connect.call_args_list if call.args[0] == 'response')
        callback(chooser, Gtk.ResponseType.ACCEPT)
    chooser.show.side_effect = show_chooser
    with patch.object(desktop_module.Gtk, 'FileChooserDialog', return_value=chooser):
        facts['download_native_key_sent'] = press_button('download')
        wait_for(lambda: destination.exists() and destination.read_bytes() == b'native download fixture')
    observed_dom = []
    def dom_done(view, result, _):
        observed_dom.append(view.run_javascript_finish(result).get_js_value().to_json(0))
    window.bots_view.run_javascript('JSON.stringify({clicked:!!window.clicked,downloadClicked:!!window.downloadClicked,focused:document.activeElement.id,origin:location.origin,error:window.fixtureError,blob:window.fixtureBlob,urlKeys:Object.getOwnPropertyNames(URL),webkit:typeof webkitURL,webkitCreate:typeof webkitURL==="undefined"?null:typeof webkitURL.createObjectURL,blobType:typeof Blob,previewWidth:document.getElementById("preview").naturalWidth})', None, dom_done, None)
    wait_for(lambda: observed_dom)
    facts['native_dom'] = json.loads(json.loads(observed_dom[0]))
    facts['file_tokens'] = file_requests
    facts['download_contents'] = destination.read_text() if destination.exists() else None
    facts['native_policies'] = native_policies
    facts['native_downloads'] = native_downloads
    facts['download_suggested'] = chooser.set_current_name.call_args.args[0] if chooser.set_current_name.called else None
    server.shutdown()
    server.server_close()
    window.bots_address = None
    window._bots_polled({'needs': 1, 'bots': 1, 'running': 1})
    facts['dot_lit'] = window.bots_dot.get_visible()
    window._bots_polled({'needs': 0, 'bots': 1, 'running': 0})
    facts['dot_off'] = not window.bots_dot.get_visible()
    facts['navigate'] = window.navigate('bots')
    drain()
    facts['visible'] = window.workspace.get_visible_child_name()
    facts['selected'] = window.nav_buttons['bots'].get_style_context().has_class('selected')
    facts['view_label'] = window.view_label.get_text()
    window.navigate('chat')
    drain()
    facts['deselected'] = not window.nav_buttons['bots'].get_style_context().has_class('selected')
    window._bots_polled(None)
    facts['stopped'] = screen(window)
    # Retry on that screen starts the runner: one `dream bots host` with this window as its parent, ours.
    window.bots_retry.clicked()
    facts['retry_commands'], facts['retry_other'] = started(popen)
    facts['retry_screen'] = screen(window)
    facts['retry_ours'] = window.bots_started_by_us
    # The page's web process ending brings the waiting screen back, with Retry.
    window.bots_stack.set_visible_child_name('web')
    window.bots_view.emit('web-process-terminated', desktop_module.WebKit2.WebProcessTerminationReason.CRASHED)
    facts['terminated'] = screen(window)
    window.destroy()
    facts['retry_signals'], facts['retry_other_signals'], _ = signals(popen)
    # A window built the production way (autostart) starts the runner as it opens and signals it as it closes.
    popen = desktop_module.subprocess.Popen = recording_popen()
    window = desktop_module.DreamWindow(sys.executable, workspace, [], autostart=True)
    drain()
    facts['autostart_commands'], facts['autostart_other'] = started(popen)
    facts['autostart_screen'] = screen(window)
    facts['autostart_ours'] = window.bots_started_by_us
    window.destroy()
    facts['autostart_signals'], facts['autostart_other_signals'], facts['autostart_waited'] = signals(popen)
    print(json.dumps(facts), flush=True)
    return 0


@unittest.skipIf(DreamWindow is None or (shutil.which('xvfb-run') is None or shutil.which('xdotool') is None), 'System Python with GTK GI and private Xvfb are required')
class BotsViewOnADisplay(unittest.TestCase):
    def test_the_real_window_has_the_bots_view(self):
        """The view, its row and dot, navigation, and the wiring: Retry and the production autostart each start one
        runner with the window as its parent, closing the window signals it, a crashed page shows Retry."""
        runtime = tempfile.mkdtemp(prefix='dream-bd-')          # short: a unix socket path has 108 characters
        self.addCleanup(shutil.rmtree, runtime, True)
        env = dict(os.environ, XDG_RUNTIME_DIR=runtime, GDK_BACKEND='broadway', BROADWAY_DISPLAY=':37',
                   NO_AT_BRIDGE='1', PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE='1',
                   DREAM_ROOT=str(Path(runtime) / 'state'), DREAM_BOTS_ROOT=str(Path(runtime) / 'bots'))
        env.pop('DISPLAY', None)
        env.pop('WAYLAND_DISPLAY', None)
        env.pop('DREAM_DESKTOP_SESSION_FILE', None)
        env['GDK_BACKEND'] = 'x11'
        env.pop('BROADWAY_DISPLAY', None)
        done = subprocess.run(['xvfb-run', '-a', '-s', '-screen 0 1440x900x24 -nolisten tcp',
                               sys.executable, __file__, '--driver'], cwd=str(ROOT), env=env,
                              capture_output=True, text=True, timeout=90)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr[-4000:])
        facts = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(facts['children'], ['studio', 'terminal', 'browser', 'bots'])
        self.assertEqual(facts['title'], 'Bots')
        self.assertEqual(facts['rows'][facts['rows'].index('sleepwalk'):], ['sleepwalk', 'artex', 'bots', 'terminal', 'browser', 'settings'])   # DREAM-776
        self.assertEqual(facts['rows'][:3], ['home', 'chat', 'agents'])   # DREAM-780: Agents directly after Chat
        self.assertEqual(facts['accessible'], 'Bots')
        self.assertEqual((facts['waiting'], facts['message'], facts['retry']), ('waiting', 'Starting Bots…', 'Retry'))
        self.assertTrue(facts['dot_hidden'] and facts['dot_in_row'] and facts['dot_class'])
        self.assertEqual(facts['popen_calls'], 0)
        self.assertEqual(facts['signin_external_handoff'], ['https://auth.example.test/native-fixture'], facts)
        self.assertTrue(facts['signin_popup_closed'])
        self.assertTrue(facts['signin_document_loaded'] and facts['signin_native_key_sent'])
        self.assertTrue(facts['download_native_key_sent'])
        self.assertEqual(facts['download_contents'], 'native download fixture', facts)
        self.assertEqual(facts['download_suggested'], 'report.txt')
        self.assertEqual(facts['file_tokens'], ['fixture'])
        self.assertEqual(facts['native_dom']['previewWidth'], 1, facts)
        self.assertNotIn('error', facts['native_dom'], facts)
        self.assertTrue(facts['dot_lit'] and facts['dot_off'])
        self.assertTrue(facts['navigate'])
        self.assertEqual((facts['visible'], facts['selected'], facts['view_label']), ('bots', True, 'Bots'))
        self.assertTrue(facts['deselected'])
        self.assertEqual(facts['stopped'], ['waiting', 'Bots stopped. Retry.', True])
        command = [facts['python'], '-m', 'dream', 'bots', 'host', '--parent', str(facts['pid'])]
        self.assertEqual(facts['retry_commands'], [command])
        # Anything else the window started is the start screen's own settings server, and nothing unknown.
        for other in facts['retry_other'] + facts['autostart_other']:
            self.assertEqual(other[:3], [facts['python'], '-m', 'dream.gui.settings_app'], other)
        self.assertEqual(facts['retry_screen'], ['waiting', 'Starting Bots…', False])
        self.assertTrue(facts['retry_ours'])
        self.assertEqual(facts['terminated'], ['waiting', 'The Bots page stopped. Retry.', True])
        self.assertEqual(facts['retry_signals'], [int(signal.SIGTERM)])              # the runner itself, by its command
        self.assertEqual((facts['retry_other_signals'], facts['autostart_other_signals']), (0, 0))
        self.assertEqual(facts['autostart_commands'], [command])
        self.assertEqual(facts['autostart_screen'], ['waiting', 'Starting Bots…', False])
        self.assertTrue(facts['autostart_ours'])
        self.assertEqual(facts['autostart_signals'], [int(signal.SIGTERM)])
        self.assertFalse(facts['autostart_waited'])


if __name__ == '__main__':
    if sys.argv[1:] == ['--driver']:
        sys.exit(driver())
    unittest.main()
