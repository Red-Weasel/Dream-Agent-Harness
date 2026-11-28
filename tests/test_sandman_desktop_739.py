"""DREAM-739: the desktop window's Auto Sandman switch, with stand-ins (no window, session or model is started).

The switch sits in the rail under Understand. A click tells the page to save it; the page's own state, read with the
rest of the poll, moves the switch without sending the click again. System GTK is optional in pytest's venv; also
run with system Python directly (as tests/test_desktop_design.py).
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from dream.desktop import window as module
    from dream.desktop.window import DreamWindow
except (ImportError, ValueError):
    DreamWindow = None

TIP = ('Auto Sandman lets your main model ask your other models for help, or to check its work, without asking you '
       'first. Choose the helpers in Settings, Sandman.')


@unittest.skipIf(DreamWindow is None, 'System GTK/VTE/WebKit bindings required')
class NativeAutoSandman(unittest.TestCase):
    def window(self, uri='http://127.0.0.1:3210/?companion=1#token=secret'):
        window = Mock(address_info=('http://127.0.0.1:3210', 'secret'), session_id='fixture', connected=True,
                      native_view='chat', syncing_sandman=False, reading_web_view=False)
        window.studio.get_uri.return_value = uri
        window._trusted_studio_document = lambda: DreamWindow._trusted_studio_document(window)
        window._set_auto_sandman = lambda on: DreamWindow._set_auto_sandman(window, on)
        window._show_sandman_state = lambda auto: DreamWindow._show_sandman_state(window, auto)
        return window

    def read(self, window, text):
        window.workspace.get_visible_child_name.return_value = 'studio'
        window.studio.run_javascript_finish.return_value.get_js_value.return_value.to_string.return_value = text
        DreamWindow._web_view_read(window, window.studio, Mock(), (window.address_info, window.native_view))

    def test_the_words_are_the_owners_and_the_page_says_the_same(self):
        self.assertEqual(module.SANDMAN_TIP, TIP)
        page = (Path(module.__file__).resolve().parents[1] / 'gui' / 'static' / 'sandman.js').read_text()
        self.assertIn("'" + TIP + "'", page)

    def test_a_click_tells_the_page_to_save_it(self):
        for on, said in ((True, 'true'), (False, 'false')):
            with self.subTest(on=on):
                window = self.window()
                DreamWindow._sandman_toggled(window, Mock(get_active=Mock(return_value=on)))
                window.sandman_knob.set_halign.assert_called_once_with(
                    module.Gtk.Align.END if on else module.Gtk.Align.START)
                window.studio.run_javascript.assert_called_once()
                script = window.studio.run_javascript.call_args.args[0]
                self.assertEqual(script, f'window.DreamSandman && window.DreamSandman.setAuto({said});')
                self.assertNotIn('secret', script)

    def test_the_switch_follows_the_page_without_sending_the_click_again(self):
        window = self.window()
        window.sandman_toggle.get_active.return_value = False
        window.sandman_toggle.set_active.side_effect = lambda on: DreamWindow._sandman_toggled(
            window, Mock(get_active=Mock(return_value=on)))
        self.read(window, 'chat|0,1|null')
        window.sandman_toggle.set_active.assert_called_once_with(True)
        window.sandman_knob.set_halign.assert_called_once_with(module.Gtk.Align.END)
        window.studio.run_javascript.assert_not_called()          # a state sync never sends another change
        self.assertFalse(window.syncing_sandman)
        window._show_understand_state.assert_called_once_with(False)   # Understand's own state is read as before
        window._highlight_navigation.assert_called_once_with('chat')

    def test_nothing_moves_when_the_switch_already_agrees_or_the_page_does_not_know_yet(self):
        window = self.window()
        window.sandman_toggle.get_active.return_value = True
        self.read(window, 'chat|1,1|null')
        window.sandman_toggle.set_active.assert_not_called()
        window._show_understand_state.assert_called_once_with(True)
        # before the page has read the state, and while a change is on its way, the poll carries no Sandman part
        for text in ('chat|1', 'chat|0|null', 'projects', 'chat|0,|null', 'chat|0,maybe|null'):
            with self.subTest(text=text):
                window = self.window()
                window._show_sandman_state = Mock()
                self.read(window, text)
                window._show_sandman_state.assert_not_called()

    def test_account_state_after_the_sandman_part_is_still_read(self):
        window = self.window()
        window.sandman_toggle.get_active.return_value = False
        self.read(window, 'chat|0,0|{"controls":{"codex":{"signed_in":true,"title":"a,b|c"}}}')
        window._show_frontier_state.assert_called_once_with({'controls': {'codex': {'signed_in': True, 'title': 'a,b|c'}}})
        window.sandman_toggle.set_active.assert_not_called()

    def test_a_late_read_from_another_page_moves_nothing(self):
        window = self.window()
        window._show_sandman_state = Mock()
        window.workspace.get_visible_child_name.return_value = 'studio'
        window.studio.run_javascript_finish.return_value.get_js_value.return_value.to_string.return_value = 'chat|0,1|null'
        DreamWindow._web_view_read(window, window.studio, Mock(), (('http://127.0.0.1:9999', 'old'), 'chat'))
        window._show_sandman_state.assert_not_called()

    def test_with_no_conversation_page_the_switch_goes_back_and_says_why(self):
        for uri in ('about:blank', 'https://evil.example/#token=secret', 'http://127.0.0.1:3210/?companion=1#token=wrong'):
            with self.subTest(uri=uri):
                window = self.window(uri)
                window.sandman_toggle.get_active.return_value = True      # the click has just turned it on
                window.sandman_toggle.set_active.side_effect = lambda on: DreamWindow._sandman_toggled(
                    window, Mock(get_active=Mock(return_value=on)))
                DreamWindow._sandman_toggled(window, Mock(get_active=Mock(return_value=True)))
                window.studio.run_javascript.assert_not_called()
                window.sandman_toggle.set_active.assert_called_once_with(False)
                self.assertEqual(window.sandman_knob.set_halign.call_args.args[0], module.Gtk.Align.START)
                window.status.assert_called_once_with('Start a conversation to change Auto Sandman.')
                self.assertFalse(window.syncing_sandman)

    def test_the_poll_asks_the_page_for_the_state_only_when_it_is_settled(self):
        window = self.window()
        window.workspace.get_visible_child_name.return_value = 'studio'
        DreamWindow._sync_web_view(window)
        script = window.studio.run_javascript.call_args.args[0]
        self.assertIn('window.DreamSandman && window.DreamSandman.state()', script)
        self.assertIn("s.loaded && !s.pending ? (s.auto ? ',1' : ',0') : ''", script)
        self.assertLess(script.index('DreamUnderstand'), script.index('DreamSandman'))
        self.assertLess(script.index('DreamSandman'), script.index('DreamFrontiers'))

    def test_the_rail_has_the_switch_directly_under_understand(self):
        """Read from the source: the real rail cannot be built without a display."""
        source = Path(module.__file__).read_text()
        under = source.index("self.sidebar.pack_start(self.understand_toggle, False, False, 0)")
        sandman = source.index("self.sidebar.pack_start(self.sandman_toggle, False, False, 0)")
        accounts = source.index("self._add_frontier_controls()", under)
        self.assertLess(under, sandman)
        self.assertLess(sandman, accounts)
        self.assertNotIn("self.sidebar.pack_start(", source[under + 10:sandman])     # nothing between the two
        built = source[under:sandman]
        for part in ("Gtk.ToggleButton()", "('nav-item', 'nav-toggle')", "set_tooltip_text(SANDMAN_TIP)",
                     "set_name('Auto Sandman')", "'dialog-information-symbolic'", "label('Auto Sandman')",
                     "add_class('nav-switch')", "add_class('nav-knob')", "connect('toggled', self._sandman_toggled)"):
            self.assertIn(part, built)
        self.assertEqual(built.count("set_tooltip_text(SANDMAN_TIP)"), 2)             # the switch and its information mark


if __name__ == '__main__':
    unittest.main()
