"""Model-free native header trust checks. Run with system Python/unittest for GI."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dream.desktop.protocol import toolbar_state
try:
    from dream.desktop.window import DreamWindow, Gtk
except (ImportError, ValueError):
    DreamWindow = None


BUTTONS = ('add', 'node', 'templates', 'tile', 'group', 'connections', 'preview', 'menu')


def snapshot(**updates):
    value = {'session_id': 'fixture', 'workspace': '/fixture', 'view': 'deepsleep',
             'controls': {key: {'label': key.title(), 'disabled': False, 'pressed': False}
                          for key in BUTTONS}}
    value.update(updates)
    return value


def legacy_controls():
    # Older clients may still send bounded selects/inputs; they are not native widgets.
    return {
        'provider': {'label': 'Provider', 'disabled': False, 'value': 'codex', 'options': [
            {'value': 'codex', 'label': 'Codex', 'disabled': False},
            {'value': 'disabled', 'label': 'Unavailable', 'disabled': True}]},
        'name': {'label': 'Terminal name', 'disabled': False, 'value': 'Claude · Research'},
        'layout': {'label': 'Text layout', 'disabled': False, 'value': 'terminal', 'options': [
            {'value': value, 'label': value.title(), 'disabled': False}
            for value in ('terminal', 'conversation', 'activity')]}}


class ToolbarProtocol(unittest.TestCase):
    def test_current_snapshot_and_malformed_stale_oversized_refused(self):
        self.assertEqual(toolbar_state(json.dumps(snapshot()), 'fixture', '/fixture'), snapshot())
        for value in [None, [], {'controls':{}}, snapshot(workspace='/other'), snapshot(session_id='old'),
                      snapshot(view='chat'), snapshot(controls={'shell':{}}),
                      snapshot(controls={'characters': {'label': 'Characters', 'disabled': False}})]:
            self.assertIsNone(toolbar_state(json.dumps(value), 'fixture', '/fixture'))
        for invalid_name in (None, 5, 'x' * 101):
            invalid = snapshot(controls=legacy_controls())
            invalid['controls']['name']['value'] = invalid_name
            self.assertIsNone(toolbar_state(json.dumps(invalid), 'fixture', '/fixture'))
        for raw in ['{', 'x' * 65537]:
            self.assertIsNone(toolbar_state(raw, 'fixture', '/fixture'))
        invalid = snapshot()
        invalid['controls']['add']['disabled'] = 'false'
        self.assertIsNone(toolbar_state(json.dumps(invalid), 'fixture', '/fixture'))

    def test_legacy_inputs_remain_valid_without_restoring_removed_controls(self):
        legacy = snapshot(controls=legacy_controls())
        self.assertEqual(toolbar_state(json.dumps(legacy), 'fixture', '/fixture'), legacy)
        for key in ('refresh', 'settings', 'node', 'templates', 'menu'):
            current = snapshot(controls={key: {'label': key, 'disabled': False, 'pressed': False}})
            self.assertEqual(toolbar_state(json.dumps(current), 'fixture', '/fixture'), current)


@unittest.skipIf(DreamWindow is None, 'System GTK bindings required')
class NativeToolbar(unittest.TestCase):
    def window(self):
        window = Mock(ds_syncing=False, native_view='deepsleep', session_id='fixture', workspace_path='/fixture',
                      address_info=('http://127.0.0.1:1234','token'), ds_snapshot=snapshot()['controls'])
        window.workspace.get_visible_child_name.return_value = 'studio'
        window._trusted_studio_document.return_value = True
        binding = (window.address_info, window.session_id, window.workspace_path)
        window.ds_binding = binding
        window._deepsleep_binding.return_value = binding
        return window

    def test_known_controls_dispatch_only_current_options_and_binding(self):
        window = self.window()
        for control in BUTTONS:
            self.assertTrue(DreamWindow._deepsleep_action(window, control))
        window.ds_snapshot.update(legacy_controls())
        self.assertTrue(DreamWindow._deepsleep_action(window, 'provider', 'codex'))
        self.assertTrue(DreamWindow._deepsleep_action(window, 'name', 'Claude · Review'))
        self.assertTrue(DreamWindow._deepsleep_action(window, 'layout', 'conversation'))
        code = window.studio.run_javascript.call_args.args[0]
        self.assertIn('DreamDeepSleepToolbar?.dispatch(', code)
        self.assertIn('"workspace": "/fixture"', code)
        self.assertNotIn('token', code)
        window.studio.run_javascript.reset_mock()
        for control, value in [('shell',None),('characters',None),('provider','disabled'),('provider','unknown'),('add','extra'),('layout','invalid'),('name','x'*101),('name',None)]:
            self.assertFalse(DreamWindow._deepsleep_action(window, control, value))
        window.studio.run_javascript.assert_not_called()

    def test_untrusted_old_workspace_inactive_view_and_sync_do_not_dispatch(self):
        for field, value in [('ds_binding',None),('native_view','chat'),('ds_syncing',True)]:
            window = self.window()
            setattr(window, field, value)
            self.assertFalse(DreamWindow._deepsleep_action(window, 'add'))
            window.studio.run_javascript.assert_not_called()
        window = self.window()
        window._trusted_studio_document.return_value = False
        self.assertFalse(DreamWindow._deepsleep_action(window, 'add'))
        window.studio.run_javascript.assert_not_called()
        window = self.window()
        window.workspace.get_visible_child_name.return_value = 'browser'
        self.assertFalse(DreamWindow._deepsleep_action(window, 'add'))
        window.studio.run_javascript.assert_not_called()

    def test_stale_async_snapshot_never_updates_new_workspace(self):
        window = self.window()
        window.studio.run_javascript_finish.return_value.get_js_value.return_value.to_string.return_value = json.dumps(snapshot())
        DreamWindow._deepsleep_state_read(window, window.studio, Mock(), ('old','fixture','/fixture'))
        window.ds_header.set_sensitive.assert_not_called()
        self.assertFalse(window.ds_reading)

    def test_navigation_hides_header_without_retaining_action_binding(self):
        window = self.window()
        window.nav_buttons = {}
        DreamWindow._highlight_navigation(window, 'deepsleep')
        window.ds_header.set_visible.assert_called_with(True)
        DreamWindow._highlight_navigation(window, 'chat')
        window.ds_header.set_visible.assert_called_with(False)
        self.assertIsNone(window.ds_binding)
        window.ds_header.set_sensitive.assert_called_with(False)

    def test_real_pill_geometry_survives_show_all_and_identity_refresh(self):
        if not Gtk.init_check([])[0]:
            self.skipTest('Display required for native geometry')
        window = self.window()
        window.sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        window.nav_labels = []
        window.frontier_message = ''
        DreamWindow._add_frontier_controls(window)
        host = Gtk.Window()
        host.add(window.sidebar)
        try:
            host.show_all()
            while Gtk.events_pending(): Gtk.main_iteration()
            before = [(row.get_preferred_height(), row.get_allocation().height) for row in window.sidebar.get_children()]
            for username in ['Research <user>', '', None, 'Long identity ' * 30]:
                DreamWindow._show_frontier_state(window, {'controls':{'codex':{'signed_in':True,'title':'Verified','username':username}}})
                host.show_all()
                while Gtk.events_pending(): Gtk.main_iteration()
                after = [(row.get_preferred_height(), row.get_allocation().height) for row in window.sidebar.get_children()]
                self.assertEqual(before, after)
                self.assertFalse(window.frontier_users['codex'].get_visible())
            # DREAM-684: a provider with no sign-in whose own Factory terminal is working is green; without it, red
            classes = lambda key: set(window.frontier_knobs[key].get_style_context().list_classes())
            DreamWindow._show_frontier_state(window, {'controls': {
                'grok': {'signed_in': False, 'terminal': True, 'status': 'signed_out', 'title': 'Grok'},
                'antigravity': {'signed_in': False, 'status': 'signed_out', 'title': 'Gemini'}}})
            self.assertIn('account-green', classes('grok'))
            self.assertIn('account-red', classes('antigravity'))
            DreamWindow._show_frontier_state(window, {'controls': {'grok': {'signed_in': False, 'status': 'signed_out'}}})
            self.assertIn('account-red', classes('grok'))
            # DREAM-688: the header gives a proof it shows its own expiry, and a newer state replaces it
            DreamWindow._show_frontier_state(window, {'controls': {
                'grok': {'signed_in': False, 'terminal': True, 'terminal_expires': 600, 'status': 'unknown'}}})
            self.assertIn('account-green', classes('grok'))
            self.assertIn('grok', window.frontier_terminal_timers)
            self.assertFalse(DreamWindow._terminal_proof_expired(window, 'grok', 'unknown'))
            self.assertIn('account-unknown', classes('grok'))
            self.assertNotIn('account-green', classes('grok'))
            DreamWindow._show_frontier_state(window, {'controls': {
                'grok': {'signed_in': False, 'terminal': True, 'terminal_expires': 600, 'status': 'signed_out'}}})
            first = window.frontier_terminal_timers['grok']
            DreamWindow._show_frontier_state(window, {'controls': {'grok': {'signed_in': True, 'status': 'signed_in'}}})
            self.assertNotIn('grok', window.frontier_terminal_timers)        # signed in: no expiry to wait for
            self.assertTrue(first)
            self.assertIn('account-green', classes('grok'))
        finally:
            host.destroy()

    def test_real_header_contains_only_action_buttons_and_dispatches_clicks(self):
        if not Gtk.init_check([])[0]:
            self.skipTest('Display required for native action buttons')
        window = self.window()
        window._layout_deepsleep_toolbar = lambda width: DreamWindow._layout_deepsleep_toolbar(window, width)
        window._deepsleep_action = lambda *args: DreamWindow._deepsleep_action(window, *args)
        header = Gtk.HeaderBar()
        DreamWindow._add_deepsleep_toolbar(window, header)
        window.ds_snapshot = snapshot()['controls']
        window.ds_binding = window._deepsleep_binding()
        self.assertEqual(tuple(window.ds_controls), BUTTONS)
        for key, button in window.ds_controls.items():
            self.assertIsInstance(button, Gtk.Button)
            self.assertNotIsInstance(button, Gtk.ComboBox)
            button.set_sensitive(True)
            button.clicked()
            payload = window.studio.run_javascript.call_args.args[0]
            self.assertIn('"control": "' + key + '"', payload)
        disabled = snapshot()
        disabled['controls']['add']['disabled'] = True
        window.studio.run_javascript_finish.return_value.get_js_value.return_value.to_string.return_value = json.dumps(disabled)
        DreamWindow._deepsleep_state_read(window, window.studio, Mock(), window.ds_binding)
        self.assertFalse(window.ds_controls['add'].get_sensitive())
        window.studio.run_javascript.reset_mock()
        self.assertFalse(DreamWindow._deepsleep_action(window, 'add'))
        window.studio.run_javascript.assert_not_called()

    def test_real_toolbar_wide_inline_and_narrow_overflow(self):
        if not Gtk.init_check([])[0]:
            self.skipTest('Display required for native geometry')
        window = self.window()
        window._layout_deepsleep_toolbar = lambda width: DreamWindow._layout_deepsleep_toolbar(window, width)
        header = Gtk.HeaderBar()
        DreamWindow._add_deepsleep_toolbar(window, header)
        window._layout_deepsleep_toolbar(2560)
        self.assertEqual(len(window.ds_inline.get_children()), 8)
        self.assertEqual(window.ds_controls['add'].get_tooltip_text(), 'Add terminal')
        self.assertFalse(window.ds_more.get_visible())
        window._layout_deepsleep_toolbar(1600)
        self.assertEqual(len(window.ds_inline.get_children()), 3)
        self.assertEqual(len(window.ds_overflow.get_children()), 5)
        window._layout_deepsleep_toolbar(720)
        self.assertEqual(len(window.ds_overflow.get_children()), 8)
        self.assertEqual(len(window.ds_inline.get_children()), 0)
        self.assertTrue(window.ds_more.get_visible())
        self.assertTrue(window.ds_more.get_child().get_visible())
        self.assertEqual(window.ds_more.get_child().get_text(), 'Controls')
        self.assertLess(header.get_preferred_width().minimum_width, 720)


    def test_real_window_header_layout_without_starting_session(self):
        if not Gtk.init_check([])[0]:
            self.skipTest('Display required for actual DreamWindow')
        import os
        import tempfile
        import time
        import cairo
        from gi.repository import Gdk

        screen = Gdk.Screen.get_default()
        resolution = screen.get_resolution()
        self.addCleanup(screen.set_resolution, resolution)
        if resolution <= 0:
            screen.set_resolution(96)
        self.enterContext(patch('dream.desktop.engine_controls.served_model', return_value=None))
        self.enterContext(patch.object(DreamWindow, '_opt_out_of_desktop_ping', return_value=False))
        with tempfile.TemporaryDirectory(prefix='dream-toolbar-workspace-') as workspace:
            window = DreamWindow(sys.executable, workspace, [], autostart=False)
            try:
                window.connected = True
                self.assertTrue(window.navigate('deepsleep'))
                self.assertEqual(window.native_view, 'deepsleep')
                self.assertEqual(tuple(window.ds_controls), BUTTONS)
                for width in (2560, 960):
                    window.resize(width, 900)
                    for step in range(200):
                        while Gtk.events_pending():
                            Gtk.main_iteration()
                        if step and step % 10 == 0:
                            window.resize(width, 900)
                        if step >= 30 and window.get_size().width == width:
                            break
                        time.sleep(.01)
                    allocation = window.get_allocation()
                    self.assertEqual(window.get_size().width, width, {
                        'header': tuple(window.get_titlebar().get_preferred_width()),
                        'body': tuple(window.get_child().get_preferred_width()),
                        'toolbar': tuple(window.ds_header.get_preferred_width()),
                        'inline': len(window.ds_inline.get_children()),
                        'overflow': len(window.ds_overflow.get_children()),
                        'allocation': allocation.width,
                    })
                    # the allocation also counts the frame GTK draws round the window (52 px on Broadway)
                    self.assertTrue(0 <= allocation.width - width <= 60, (allocation.width, width))
                    # DREAM-680: and every visible control of the toolbar lies inside the header
                    header = window.ds_header.get_allocation()
                    shown = [c for c in [*window.ds_inline.get_children(), window.ds_more] if c.get_visible() and c.get_mapped()]
                    self.assertTrue(shown)
                    for control in shown:
                        place = control.translate_coordinates(window.ds_header, 0, 0)
                        self.assertIsNotNone(place)
                        self.assertTrue(-1 <= place[0] and place[0] + control.get_allocated_width() <= header.width + 1,
                                        (place, control.get_allocated_width(), header.width))
                    self.assertTrue(window.ds_header.get_visible())
                    if width == 2560:
                        self.assertEqual(len(window.ds_inline.get_children()), 8)
                    else:
                        self.assertEqual(len(window.ds_overflow.get_children()), 8)
                        label = window.ds_more.get_child()
                        self.assertTrue(label.get_visible())
                        self.assertGreater(label.get_allocation().width, 20)
                        self.assertGreaterEqual(label.get_allocation().width,
                                                label.get_preferred_width().minimum_width)
                    before = tuple(window.get_size())
                    for username in ('reader@example.test', '', 'Long identity ' * 30):
                        window._show_frontier_state({'controls': {'codex': {
                            'signed_in': True, 'title': 'Verified', 'username': username,
                        }}})
                        window.show_all()
                        while Gtk.events_pending():
                            Gtk.main_iteration()
                        self.assertEqual(tuple(window.get_size()), before)
                        self.assertFalse(window.frontier_users['codex'].get_visible())
                    self.assertIsNone(window.child_pid)
                    self.assertFalse(window.running)
                    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, allocation.width, allocation.height)
                    window.draw(cairo.Context(surface))
                    folder = os.environ.get('DREAM_TOOLBAR_NATIVE_SHOTS')
                    if folder:
                        Path(folder).mkdir(parents=True, exist_ok=True)
                        surface.write_to_png(str(Path(folder) / f'native-toolbar-{width}.png'))
            finally:
                window.destroy()


if __name__ == '__main__':
    unittest.main()
