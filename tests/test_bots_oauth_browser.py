"""Native authorization handoff cannot silently load providers inside Dream."""
import unittest
from unittest.mock import Mock, patch

try:
    from dream.desktop import window as desktop
except ModuleNotFoundError as error:
    if error.name != 'gi':
        raise
    desktop = None


@unittest.skipIf(desktop is None, 'System Python with GTK GI is required')
class AuthorizationBrowser(unittest.TestCase):
    def test_launcher_failure_keeps_authorization_external(self):
        window = Mock()
        with patch.object(desktop.Gio.AppInfo, 'launch_default_for_uri', side_effect=desktop.GLib.Error('fixture launcher failed')):
            result = desktop.DreamWindow._open_in_default_browser(window, 'https://login.example.invalid/authorize?state=fixture')
        self.assertFalse(result)
        window.browser.navigate.assert_not_called()
        window.workspace.set_visible_child_name.assert_not_called()
        self.assertIn('default browser', window.status.call_args.args[0])
        self.assertNotIn('state=', window.status.call_args.args[0])

    def test_false_launcher_result_is_not_reported_as_success(self):
        window = Mock()
        with patch.object(desktop.Gio.AppInfo, 'launch_default_for_uri', return_value=False):
            result = desktop.DreamWindow._open_in_default_browser(window, 'https://login.example.invalid/authorize')
        self.assertFalse(result)
        window.browser.navigate.assert_not_called()
        self.assertNotIn('Opened', window.status.call_args.args[0])

    def test_success_hands_off_exact_url_once(self):
        window = Mock()
        url = 'https://login.example.invalid/authorize?state=fixture'
        with patch.object(desktop.Gio.AppInfo, 'launch_default_for_uri', return_value=True) as launch:
            result = desktop.DreamWindow._open_in_default_browser(window, url)
        self.assertTrue(result)
        launch.assert_called_once_with(url, None)
        window.browser.navigate.assert_not_called()

    def test_ordinary_page_can_explicitly_keep_existing_browser_fallback(self):
        window = Mock()
        url = 'https://docs.example.invalid/page'
        with patch.object(desktop.Gio.AppInfo, 'launch_default_for_uri', side_effect=desktop.GLib.Error('fixture launcher failed')):
            desktop.DreamWindow._open_in_default_browser(window, url, embedded_fallback=True)
        window.browser.navigate.assert_called_once_with(url)
        window.workspace.set_visible_child_name.assert_called_once_with('browser')


if __name__ == '__main__':
    unittest.main()
