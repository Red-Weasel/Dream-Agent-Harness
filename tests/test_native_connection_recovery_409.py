"""Native provider reconnect: fake HTTP, no server, model, process or GTK window."""
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dream.desktop import connection_recovery as recovery

try:
    from dream.desktop.window import DreamWindow
except (ImportError, ValueError):
    DreamWindow = None


class RecoveryHTTP(unittest.TestCase):
    def response(self, data=None):
        if data is None:
            data = {'ok': True, 'result': {'session_id': 'fixture', 'message': 'Resume requested; no prompt replayed.',
                                         'resumed': False, 'resume_requested': True, 'prompt_replayed': False}}
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = json.dumps(data).encode()
        return response

    def test_one_authenticated_request_without_proxy_redirect_fresh_or_replay(self):
        with patch.object(recovery, 'build_opener') as build:
            build.return_value.open.return_value = self.response()
            result = recovery.reconnect_provider(('http://127.0.0.1:3210', 'secret'), 'fixture')
        self.assertIn('Resume requested', result)
        handlers = build.call_args.args
        self.assertEqual(handlers[0].proxies, {})
        self.assertIsNone(handlers[1].redirect_request(None, None, 302, '', {}, 'https://example.invalid'))
        request = build.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, 'http://127.0.0.1:3210/api/control')
        self.assertEqual(request.get_header('X-dream-token'), 'secret')
        self.assertEqual(json.loads(request.data), {'action': 'connection_reconnect', 'session_id': 'fixture', 'fresh': False})
        build.return_value.open.assert_called_once()
        self.assertEqual(build.return_value.open.call_args.kwargs['timeout'], 30)

    def test_invalid_binding_never_sends_token(self):
        for base in ('https://example.invalid', 'http://localhost:3210', 'http://127.0.0.1:3210/x',
                     'http://secret@127.0.0.1:3210', 'http://127.0.0.1:3210?x=1', 'http://127.0.0.1:65536'):
            with self.subTest(base=base), patch.object(recovery, 'build_opener') as build:
                with self.assertRaises(recovery.RecoveryError):
                    recovery.reconnect_provider((base, 'secret'), 'fixture')
                build.assert_not_called()

    def test_timeout_is_unconfirmed_and_not_retried_or_leaked(self):
        with patch.object(recovery, 'build_opener') as build:
            build.return_value.open.side_effect = TimeoutError('secret')
            with self.assertRaisesRegex(recovery.RecoveryError, 'unconfirmed') as error:
                recovery.reconnect_provider(('http://127.0.0.1:3210', 'secret'), 'fixture')
        self.assertNotIn('secret', str(error.exception))
        build.return_value.open.assert_called_once()

    def test_error_keeps_explicit_fresh_guidance_without_retry(self):
        with patch.object(recovery, 'build_opener') as build:
            build.return_value.open.side_effect = HTTPError('http://127.0.0.1:3210/api/control', 400, '', {},
                io.BytesIO(b'{"error":"Use /reconnect fresh explicitly"}'))
            with self.assertRaisesRegex(recovery.RecoveryError, '/reconnect fresh'):
                recovery.reconnect_provider(('http://127.0.0.1:3210', 'secret'), 'fixture')
        build.return_value.open.assert_called_once()

    def test_response_bounds_binding_and_shape(self):
        invalid = [b'x' * 32769, b'not json', b'[]', b'{"ok":true,"result":{}}',
                   b'{"ok":true,"result":{"session_id":"other","message":"ok","prompt_replayed":false}}']
        for body in invalid:
            with self.subTest(body=body[:80]), patch.object(recovery, 'build_opener') as build:
                response = self.response()
                response.read.return_value = body
                build.return_value.open.return_value = response
                with self.assertRaises(recovery.RecoveryError):
                    recovery.reconnect_provider(('http://127.0.0.1:3210', 'secret'), 'fixture')
                response.read.assert_called_once_with(32769)

    def test_credentials_and_control_characters_are_not_displayed(self):
        with patch.object(recovery, 'build_opener') as build:
            build.return_value.open.return_value = self.response({'ok': True, 'result': {
                'session_id': 'fixture', 'message': 'secret\x1b\x00\nResume requested', 'prompt_replayed': False}})
            message = recovery.reconnect_provider(('http://127.0.0.1:3210', 'secret'), 'fixture')
        self.assertEqual(message, '[redacted] Resume requested')

    def test_redirect_and_authorization_errors_never_echo_body(self):
        for code in (302, 307, 401, 403):
            with self.subTest(code=code), patch.object(recovery, 'build_opener') as build:
                build.return_value.open.side_effect = HTTPError('http://127.0.0.1:3210/api/control', code, '', {},
                    io.BytesIO(b'{"error":"secret"}'))
                with self.assertRaises(recovery.RecoveryError) as error:
                    recovery.reconnect_provider(('http://127.0.0.1:3210', 'secret'), 'fixture')
                self.assertNotIn('secret', str(error.exception))
                build.return_value.open.assert_called_once()


@unittest.skipIf(DreamWindow is None, 'System GTK/VTE/WebKit bindings required')
class RecoveryWindow(unittest.TestCase):
    def window(self):
        return Mock(running=True, stopped=False, address_info=('http://127.0.0.1:3210', 'secret'),
                    session_id='fixture', child_pid=321, _provider_reconnect_pending=None)

    def test_missing_route_guides_without_injecting(self):
        window = self.window()
        window.address_info = None
        DreamWindow._reconnect_provider_clicked(window)
        self.assertIn('/reconnect', window.status.call_args.args[0])
        window.terminal.feed_child.assert_not_called()
        window.start_terminal.assert_not_called()

    def test_ended_process_guides_to_new_session(self):
        window = self.window()
        window.running = False
        DreamWindow._reconnect_provider_clicked(window)
        self.assertIn('New session', window.status.call_args.args[0])
        window.terminal.feed_child.assert_not_called()

    def test_worker_queues_ui_result_without_running_http_on_click(self):
        window = self.window()
        with patch('dream.desktop.window.threading.Thread') as thread, \
             patch('dream.desktop.window.reconnect_provider', return_value='Resume requested') as request, \
             patch('dream.desktop.window.GLib.idle_add') as idle:
            DreamWindow._reconnect_provider_clicked(window)
            request.assert_not_called()
            thread.return_value.start.assert_called_once()
            thread.call_args.kwargs['target']()
            request.assert_called_once_with(window.address_info, 'fixture')
            idle.assert_called_once()
        window.terminal.feed_child.assert_not_called()
        window.provider_reconnect.set_sensitive.assert_called_with(False)

    def test_stale_result_does_not_change_new_session_or_claim_success(self):
        window = self.window()
        binding = (window.address_info, 'fixture', window.child_pid)
        window._provider_reconnect_pending = binding
        window.session_id = 'new'
        DreamWindow._provider_reconnect_result(window, binding, 'Resume requested')
        window.status.assert_not_called()
        self.assertIsNone(window._provider_reconnect_pending)

    def test_changed_binding_before_worker_sends_nothing(self):
        window = self.window()
        with patch('dream.desktop.window.threading.Thread') as thread, \
             patch('dream.desktop.window.reconnect_provider') as request, \
             patch('dream.desktop.window.GLib.idle_add'):
            DreamWindow._reconnect_provider_clicked(window)
            window.address_info = ('http://127.0.0.1:9999', 'other-token')
            thread.call_args.kwargs['target']()
            request.assert_not_called()

    def test_double_click_cannot_queue_duplicate_reconnect(self):
        window = self.window()
        with patch('dream.desktop.window.threading.Thread') as thread:
            DreamWindow._reconnect_provider_clicked(window)
            DreamWindow._reconnect_provider_clicked(window)
            thread.assert_called_once()
        self.assertIn('No second request', window.status.call_args.args[0])

    def test_old_result_cannot_clear_new_pending_request(self):
        window = self.window()
        old = (window.address_info, 'old', window.child_pid)
        new = (window.address_info, window.session_id, window.child_pid)
        window._provider_reconnect_pending = new
        DreamWindow._provider_reconnect_result(window, old, 'old message')
        self.assertEqual(window._provider_reconnect_pending, new)
        window.status.assert_not_called()
        window.provider_reconnect.set_sensitive.assert_not_called()

    def test_exact_result_displays_message_without_auth_or_resume_claim(self):
        window = self.window()
        binding = (window.address_info, window.session_id, window.child_pid)
        window._provider_reconnect_pending = binding
        DreamWindow._provider_reconnect_result(window, binding, 'Resume requested; no prompt replayed.')
        window.status.assert_called_once_with('Resume requested; no prompt replayed.')
        window.provider_reconnect.set_sensitive.assert_called_once_with(True)


if __name__ == '__main__':
    unittest.main()
