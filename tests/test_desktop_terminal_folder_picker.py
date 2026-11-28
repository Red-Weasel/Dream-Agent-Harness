"""Native folder selection returns only to its requesting trusted document."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from dream.desktop.window import DreamWindow, GLib, Gtk, WebKit2
except ImportError:
    DreamWindow = None


@unittest.skipIf(DreamWindow is None, 'System GTK bindings required')
class TerminalFolderPicker(unittest.TestCase):
    def setUp(self):
        self.window = SimpleNamespace(
            studio=Mock(), workspace=Mock(), studio_stack=Mock(),
            _trusted_studio_document=Mock(return_value=True),
            _terminal_folder_pick=None, _terminal_folder_epoch=0,
        )
        self.window.studio.get_uri.return_value = 'http://127.0.0.1:1234/?companion=1#token=fixture'
        self.window.workspace.get_visible_child_name.return_value = 'studio'
        self.window.studio_stack.get_visible_child_name.return_value = 'web'
        self.dialog = Mock()
        self.factory = patch('dream.desktop.window.Gtk.FileChooserDialog', return_value=self.dialog)
        self.chooser = self.factory.start()
        self.addCleanup(self.factory.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name) / "repo 'with quotes' "
        self.folder.mkdir()

    def request(self, payload=None):
        result = Mock()
        result.get_js_value.return_value.is_string.return_value = True
        result.get_js_value.return_value.to_string.return_value = json.dumps(
            payload if payload is not None else {'request_id': 'request-1', 'folder': str(self.folder)})
        return result

    def open(self, payload=None):
        return DreamWindow._choose_terminal_folder(self.window, self.window.studio, self.request(payload))

    def respond(self, answer):
        response = next(c.args[1] for c in self.dialog.connect.call_args_list if c.args[0] == 'response')
        response(self.dialog, answer)

    def detail(self):
        script = self.window.studio.run_javascript.call_args.args[0]
        return json.loads(script.split('{detail:', 1)[1].rsplit('}));', 1)[0])

    def test_folder_selected_preserves_spaces_and_only_returns_path(self):
        self.assertTrue(self.open())
        self.chooser.assert_called_once_with(title='Choose terminal repository', transient_for=self.window,
                                            modal=True, action=Gtk.FileChooserAction.SELECT_FOLDER)
        self.dialog.set_local_only.assert_called_once_with(True)
        self.dialog.set_create_folders.assert_called_once_with(False)
        self.dialog.set_current_folder.assert_called_once_with(str(self.folder))
        self.dialog.run.assert_not_called()
        self.dialog.get_filename.return_value = str(self.folder)
        self.respond(Gtk.ResponseType.ACCEPT)
        self.assertEqual(self.detail(), {'request_id': 'request-1', 'folder': str(self.folder)})
        self.assertIsNone(self.window._terminal_folder_pick)
        self.dialog.destroy.assert_called_once()
        self.assertFalse(hasattr(self.window, 'cwd'))

    def test_cancel_returns_null_without_reading_filename(self):
        self.assertTrue(self.open())
        self.respond(Gtk.ResponseType.CANCEL)
        self.assertEqual(self.detail(), {'request_id': 'request-1', 'folder': None})
        self.dialog.get_filename.assert_not_called()

    def test_untrusted_or_hidden_view_cannot_open(self):
        self.window._trusted_studio_document.return_value = False
        self.assertFalse(self.open())
        self.window._trusted_studio_document.return_value = True
        self.window.workspace.get_visible_child_name.return_value = 'browser'
        self.assertFalse(self.open())
        self.window.workspace.get_visible_child_name.return_value = 'studio'
        self.window.studio_stack.get_visible_child_name.return_value = 'welcome'
        self.assertFalse(self.open())
        self.chooser.assert_not_called()

    def test_foreign_view_cannot_open(self):
        self.assertFalse(DreamWindow._choose_terminal_folder(self.window, Mock(), self.request()))
        self.chooser.assert_not_called()

    def test_bad_requests_do_not_open(self):
        for value in [[], {}, {'request_id': '', 'folder': ''}, {'request_id': 'x' * 129, 'folder': ''},
                      {'request_id': 'x', 'folder': 3}, {'request_id': 'x', 'folder': 'x' * 4097},
                      {'request_id': 'x', 'folder': '\0'}, {'request_id': 'x\n', 'folder': ''}]:
            with self.subTest(value=value):
                self.assertFalse(self.open(value))
        self.chooser.assert_not_called()

    def test_duplicate_presents_existing_dialog(self):
        self.assertTrue(self.open())
        self.assertFalse(self.open())
        self.chooser.assert_called_once()
        self.dialog.present.assert_called_once()

    def test_navigation_even_same_uri_discards_late_selection(self):
        self.assertTrue(self.open())
        self.dialog.get_filename.return_value = str(self.folder)
        DreamWindow._terminal_folder_navigation(self.window, self.window.studio, WebKit2.LoadEvent.STARTED)
        self.assertEqual(self.window._terminal_folder_epoch, 1)
        self.assertIsNone(self.window._terminal_folder_pick)
        self.respond(Gtk.ResponseType.ACCEPT)
        self.window.studio.run_javascript.assert_not_called()

    def test_changed_uri_drops_selected_path(self):
        self.assertTrue(self.open())
        self.window.studio.get_uri.return_value = 'http://127.0.0.1:1234/?companion=1#token=new'
        self.dialog.get_filename.return_value = str(self.folder)
        self.respond(Gtk.ResponseType.ACCEPT)
        self.window.studio.run_javascript.assert_not_called()

    def test_trust_or_visibility_lost_drops_selected_path(self):
        self.assertTrue(self.open())
        self.window._trusted_studio_document.return_value = False
        self.dialog.get_filename.return_value = str(self.folder)
        self.respond(Gtk.ResponseType.ACCEPT)
        self.window.studio.run_javascript.assert_not_called()

    def test_removed_folder_reports_error_without_path(self):
        self.assertTrue(self.open())
        self.folder.rmdir()
        self.dialog.get_filename.return_value = str(self.folder)
        self.respond(Gtk.ResponseType.ACCEPT)
        self.assertIsNone(self.detail()['folder'])
        self.assertIn('no longer available', self.detail()['error'])

    def test_initial_missing_or_relative_folder_uses_chooser_default(self):
        self.assertTrue(self.open({'request_id': 'request-1', 'folder': 'relative'}))
        self.dialog.set_current_folder.assert_not_called()

    def test_chooser_failure_releases_pending_and_reports_error(self):
        self.dialog.show.side_effect = GLib.Error('fixture error')
        self.assertFalse(self.open())
        self.assertIsNone(self.window._terminal_folder_pick)
        self.assertIsNone(self.detail()['folder'])
        self.assertIn('could not open', self.detail()['error'])
        self.dialog.destroy.assert_called_once()

    def test_disappeared_document_delivery_does_not_lock_next_request(self):
        self.assertTrue(self.open())
        self.window.studio.run_javascript.side_effect = GLib.Error('document closed')
        self.respond(Gtk.ResponseType.CANCEL)
        self.assertIsNone(self.window._terminal_folder_pick)
        self.window.studio.run_javascript.side_effect = None
        self.assertTrue(self.open({'request_id': 'request-2', 'folder': str(self.folder)}))
        self.assertEqual(self.chooser.call_count, 2)

    def test_non_directory_selection_is_not_returned(self):
        file = self.folder / 'plain-file'
        file.write_text('fixture')
        self.assertTrue(self.open())
        self.dialog.get_filename.return_value = str(file)
        self.respond(Gtk.ResponseType.ACCEPT)
        self.assertIsNone(self.detail()['folder'])
        self.assertIn('no longer available', self.detail()['error'])

    def test_registers_only_current_studio_manager(self):
        self.window._choose_terminal_folder = Mock()
        self.window._terminal_folder_navigation = Mock()
        DreamWindow._register_terminal_folder_picker(self.window)
        manager = self.window.studio.get_user_content_manager.return_value
        manager.register_script_message_handler.assert_called_once_with('dreamChooseTerminalFolder')
        self.window.studio.connect.assert_called_once_with('load-changed', self.window._terminal_folder_navigation)


if __name__ == '__main__':
    unittest.main()
