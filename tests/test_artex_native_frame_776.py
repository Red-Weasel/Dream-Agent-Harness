"""DREAM-776 (the owner, 2026-11-27: [feedback]): in the desktop window ARTEX's own
local page loads in the ARTEX page's frame. Before, the window's navigation rule let only Dream's own pages load in its
views, so the frame was refused (or sent to the Browser view) and the page around it, with the setup token, was lost.
Runs with the system Python (GTK, WebKit); skipped elsewhere."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    from dream.desktop import window as desktop
    from dream.desktop.window import DreamWindow, WebKit2
    from dream.desktop.workspace_window import WorkspaceWindow
except ModuleNotFoundError as exc:
    if exc.name != 'gi':
        raise
    DreamWindow = desktop = WorkspaceWindow = None


def decision(uri, kind_gesture=False):
    request = SimpleNamespace(get_uri=lambda: uri)
    action = SimpleNamespace(get_request=lambda: request, is_user_gesture=lambda: kind_gesture)
    return SimpleNamespace(get_navigation_action=lambda: action, ignore=Mock())


@unittest.skipIf(DreamWindow is None, 'System Python with GTK GI is required')
class ArtexFrame(unittest.TestCase):
    def setUp(self):
        self.data = Path(tempfile.mkdtemp())
        (self.data / 'config').mkdir()
        (self.data / 'config' / 'artex.json').write_text(json.dumps({'folder': '/x', 'port': 18787}))
        patcher = patch.object(desktop.config, 'DATA_DIR', self.data)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.nav = WebKit2.PolicyDecisionType.NAVIGATION_ACTION
        self.popup = WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION

    def window(self):
        return SimpleNamespace(page_base=None, address_info=('http://127.0.0.1:4000', 'tok'),
                               workspace=Mock(), browser=Mock(), studio=object(), conversations={})

    def test_only_artexs_saved_local_address_counts(self):
        self.assertTrue(desktop._artex_frame('http://127.0.0.1:18787/setup/'))
        self.assertTrue(desktop._artex_frame('http://127.0.0.1:18787'))
        for other in ('http://127.0.0.1:187870/', 'http://127.0.0.1:8787/', 'http://localhost:18787/', 'https://example.com/'):
            self.assertFalse(desktop._artex_frame(other), other)
        (self.data / 'config' / 'artex.json').unlink()
        self.assertFalse(desktop._artex_frame('http://127.0.0.1:18787/'))

    def test_the_main_view_loads_it_and_still_sends_other_sites_to_the_browser(self):
        win = self.window()
        artex = decision('http://127.0.0.1:18787/setup/')
        self.assertFalse(DreamWindow._studio_policy(win, None, artex, self.nav))           # allowed: WebKit goes on
        artex.ignore.assert_not_called()
        win.browser.navigate.assert_not_called()
        other = decision('https://example.com/', kind_gesture=True)
        self.assertTrue(DreamWindow._studio_policy(win, None, other, self.nav))
        other.ignore.assert_called_once()
        win.browser.navigate.assert_called_once_with('https://example.com/')
        opened = decision('http://127.0.0.1:18787/x', kind_gesture=True)                   # a new window is not the frame
        self.assertTrue(DreamWindow._studio_policy(win, None, opened, self.popup))

    def test_a_conversations_view_loads_it_too_and_nothing_else_outside(self):
        win = self.window()
        view = object()
        artex = decision('http://127.0.0.1:18787/dashboard/')
        self.assertFalse(WorkspaceWindow._studio_policy(win, view, artex, self.nav))
        artex.ignore.assert_not_called()
        other = decision('https://example.com/')
        self.assertTrue(WorkspaceWindow._studio_policy(win, view, other, self.nav))
        other.ignore.assert_called_once()


if __name__ == '__main__':
    unittest.main()
