"""Dream native chat workspace with Terminal and independent Browser tabs."""
from __future__ import annotations

import argparse
import itertools
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, quote, unquote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
gi.require_version('Vte', '2.91')
gi.require_version('WebKit2', '4.1')
from gi.repository import Gdk, Gio, GLib, Gtk, Pango, Vte, WebKit2

from ..bots.paths import runner_discovery
from .bots_notifications import NotificationTracker
from .. import config
from . import close_intent, engine_controls
from .browser import Browser, button, label, webview
from .crash_log import keep_out_of_realtime as crash_log_keep_out_of_realtime
from .crash_log import ENV as CRASH_LOG_ENV, arm_window as crash_log_arm_window, watch_alive as crash_log_watch_alive, exempt_from_oomd as crash_log_exempt_oomd
from .crash_log import register_window_helper, unregister_window_helper
from .connection_recovery import RecoveryError, reconnect_provider
from .protocol import (LoginTracker, login_ack, session_address, session_status,
                       TOOLBAR_SELECTS, TOOLBAR_INPUTS, TOOLBAR_BUTTONS, toolbar_state)
from .login_terminal import LoginTerminal
from .onboarding import Onboarding

HERE = Path(__file__).resolve().parent


def _artex_frame(uri: str) -> bool:
    """DREAM-776: ARTEX's own local page (the port saved in data/config/artex.json), which Dream's ARTEX page shows in a
    frame. The frame is sandboxed without top navigation, so ARTEX can load there but cannot move Dream's page."""
    try:
        saved = json.loads((Path(config.DATA_DIR) / 'config' / 'artex.json').read_text())
        port = int(saved.get('port') or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    base = f'http://127.0.0.1:{port}'
    return port > 0 and (uri == base or uri.startswith(base + '/'))
WEB_VIEWS = frozenset(('home', 'chat', 'nested', 'studio', 'projects', 'optimizer', 'skills', 'memory', 'sleepwalk', 'understand', 'settings', 'deepsleep', 'artex', 'agents', 'lab'))
# DREAM-739: the words on the Auto Sandman switch and its information mark; the page's own rail says the same.
SANDMAN_TIP = ('Auto Sandman lets your main model ask your other models for help, or to check its work, '
               'without asking you first. Choose the helpers in Settings, Sandman.')
# The fatal signals faulthandler records (DREAM-086); the window itself stops a session only with /quit, SIGINT or Ctrl+D.
CRASH_SIGNALS = frozenset((signal.SIGSEGV, signal.SIGBUS, signal.SIGILL, signal.SIGFPE, signal.SIGABRT))
# "Open in browser" (DREAM-111): the session's page server, a loopback origin with a token path.
PAGE_BASE = re.compile(r'http://127\.0\.0\.1:([0-9]{1,5})/[A-Za-z0-9_-]{40,}/')
# How long Studio's web process may stop answering before it is ended (DREAM-297): a previewed page's scripts run
# in that same process, so one that never returns freezes all of Studio, and no click can bring it back.
STUDIO_HANG_S = 10
# The Bots view (DREAM-300): how often the runner is asked whether a bot needs the owner, and how long a runner this
# window started has to publish its address before the view says it did not start.
BOTS_POLL_S = 3
BOTS_START_S = 60


def bots_runner_address(path: Path) -> tuple[str, str] | None:
    """(base, token) of the live Bots runner its discovery file names, else None: the record's pid must still be
    a process, and the record a token-guarded loopback address (the session rule, session_address). The runner's
    own reader (dream.bots.runner.read_discovery) is not used here: it imports the server, which the system Python
    this window runs under does not have."""
    try:
        if path.stat().st_size > 8192:
            return None
        data = json.loads(path.read_text())
        pid = data.get('pid') if isinstance(data, dict) else None
        if not isinstance(pid, int) or pid <= 0:
            return None
        os.kill(pid, 0)   # ProcessLookupError once the runner has gone
    except (OSError, ValueError):
        return None
    return session_address(path, pid)


def page_base(state) -> str | None:
    """The page origin a session reports in /api/desktop, or None unless it is exactly a
    loopback http base with a token path: only those URLs go to the default browser."""
    base = state.get('page_base') if isinstance(state, dict) else None
    match = PAGE_BASE.fullmatch(base) if isinstance(base, str) else None
    return base if match and 0 < int(match.group(1)) < 65536 else None


def color(value: str) -> Gdk.RGBA:
    result = Gdk.RGBA()
    result.parse(value)
    return result


def _note(text: str) -> None:
    """One dated line on stderr (the journal, from the desktop menu): the order of events around a crash."""
    try:
        print(f"[dream desktop {time.strftime('%Y-%m-%d %H:%M:%S')}] {text}", file=sys.stderr, flush=True)
    except OSError:
        pass   # the terminal that started a checkout launch has gone


_CRASH_LOG_SERIAL = itertools.count(1)


class DreamWindow(Gtk.Window):
    def __init__(self, python: str, cwd: str, cli_args: list[str], *, autostart: bool = True):
        super().__init__(title='Dream — Workspace')
        self.python, self.cwd, self.cli_args = python, cwd, cli_args
        self.child_pid: int | None = None
        self.crash_log: Path | None = None
        self.running = False
        self.closing = False
        self.polling = False
        self.stopped = False
        self.address_info = None
        self.page_base = None
        self.connected = False
        self.session_id = ''
        self._provider_reconnect_pending = None
        self._account_popups = set()
        self._accounts_requested = False
        self.settings_process = None
        self.settings_view = None
        self.settings_address = None
        self.settings_timer = None
        self.startup_view = 'home'
        self.setup_return_view = 'home'
        self.reading_startup_view = False
        self.startup_failed = False
        self.native_view = 'home'
        self.reading_web_view = False
        self.studio_failed = False
        self.studio_hang = 0
        self.last_connect = 0.0
        self.show_sequence = 0
        self.zoom = 1.0
        self.fullscreen_on = False
        self.private = tempfile.TemporaryDirectory(prefix='dream-desktop-')
        self.discovery = Path(self.private.name) / 'session.json'
        self.launch_status = Path(self.private.name) / 'startup-status.json'
        self.launch_request = None
        # Provider sign-in (DREAM-246): a separate window with its own terminal and process. It shares no state
        # with the session terminal below; the only thing it is given from here is the status bar.
        self.login = LoginTerminal(self, Gtk, Vte, GLib, notify=self.status, repo_root=str(HERE.parents[1]),
                                   strip_env=(CRASH_LOG_ENV,))
        self.login_tracker = LoginTracker()
        self.login_sending = False
        self.set_default_size(1600, 1000)
        self.set_size_request(720, 520)
        branding = HERE.parent / 'gui' / 'static'
        self.set_icon_from_file(str(branding / 'dream-app-icon.png'))
        self.set_wmclass('dream-desktop', 'Dream')
        provider = Gtk.CssProvider()
        provider.load_from_path(str(HERE / 'style.css'))
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        header = Gtk.HeaderBar(show_close_button=True)
        brand = Gtk.Box(spacing=11)
        icon = Gtk.Image.new_from_file(str(branding / 'dream-app-icon.png'))     # DREAM-777: the app icon
        icon.set_pixel_size(46)
        # SVG raster size is controlled by the pixbuf so the header stays compact.
        from gi.repository import GdkPixbuf
        icon.set_from_pixbuf(GdkPixbuf.Pixbuf.new_from_file_at_scale(str(branding / 'dream-app-icon.png'), 46, 46, True))
        brand.pack_start(icon, False, False, 0)
        wordmark = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        wordmark.pack_start(label('DREAM', 'brand'), False, False, 0)
        wordmark.pack_start(label('BUILD · EXPLORE · ALIGN', 'brand-tagline'), False, False, 0)
        brand.pack_start(wordmark, False, False, 0)
        header.pack_start(brand)
        self.session_label = label('Choose an engine', 'pill')
        self.session_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.session_label.set_max_width_chars(28)
        # Provider selection lives below Understand; do not duplicate it as a title-bar pill.
        self._add_deepsleep_toolbar(header)
        header.pack_end(button('view-fullscreen-symbolic', 'Fullscreen (F11)', lambda _: self.toggle_fullscreen()))
        header.pack_end(button('help-about-symbolic', 'Keyboard shortcuts', self.shortcuts))
        header.pack_end(button('document-edit-symbolic', 'Optimize prompt', lambda _: self.navigate('optimizer')))
        self.set_titlebar(header)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.add(root)

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        terminalbar = Gtk.Box(spacing=8)
        terminalbar.get_style_context().add_class('toolbar')
        terminalbar.get_style_context().add_class('terminalbar')
        terminalbar.pack_start(label('Terminal'), False, False, 0)
        terminalbar.pack_start(label('Your familiar Dream CLI', 'muted'), True, True, 4)
        terminalbar.pack_end(button('edit-find-symbolic', 'Find in terminal (Ctrl+Shift+F)', lambda _: self.find_terminal()), False, False, 0)
        terminalbar.pack_end(button('edit-copy-symbolic', 'Copy selection (Ctrl+Shift+C)', lambda _: self.terminal.copy_clipboard_format(Vte.Format.TEXT)), False, False, 0)
        self.restart = Gtk.Button(label='New session')
        self.restart.set_tooltip_text('Start a new Dream session after the current session exits')
        self.restart.connect('clicked', lambda _: self.new_session())
        self.restart.set_sensitive(False)
        terminalbar.pack_end(self.restart, False, False, 0)
        self.provider_reconnect = Gtk.Button(label='Reconnect provider')
        self.provider_reconnect.set_tooltip_text('Reconnect this session’s provider without replaying your prompt')
        self.provider_reconnect.connect('clicked', self._reconnect_provider_clicked)
        terminalbar.pack_end(self.provider_reconnect, False, False, 0)
        left.pack_start(terminalbar, False, False, 0)
        self.searchbar = Gtk.SearchBar()
        searchbox = Gtk.Box(spacing=6)
        self.search = Gtk.SearchEntry(placeholder_text='Find in terminal history')
        self.search.connect('search-changed', self._terminal_search)
        self.search.connect('activate', lambda _: self.terminal.search_find_next())
        searchbox.pack_start(self.search, True, True, 0)
        searchbox.pack_start(button('go-up-symbolic', 'Previous terminal match', lambda _: self.terminal.search_find_previous()), False, False, 0)
        searchbox.pack_start(button('go-down-symbolic', 'Next terminal match', lambda _: self.terminal.search_find_next()), False, False, 0)
        self.searchbar.add(searchbox)
        self.searchbar.connect_entry(self.search)
        self.searchbar.set_show_close_button(True)
        left.pack_start(self.searchbar, False, False, 0)
        self.terminal = Vte.Terminal()
        self.terminal.connect('key-press-event', self._terminal_keys)
        self.terminal.set_font(Pango.FontDescription('DejaVu Sans Mono 11'))
        self.terminal.set_colors(color('#F2F2F2'), color('#000000'), [color(x) for x in (
            '#14262e', '#ff877e', '#87d9a4', '#e9c983', '#84b9f2', '#b99aff', '#5ee7f2', '#d4e4eb',
            '#6a8291', '#ffaaa3', '#b0efbd', '#ffe0a1', '#a8d0ff', '#d2b9ff', '#8ef3fa', '#ffffff')])
        self.terminal.set_color_cursor(color('#F0609E'))
        self.terminal.set_scrollback_lines(20000)
        self.terminal.set_scroll_on_output(False)
        self.terminal.set_scroll_on_keystroke(True)
        self.terminal.set_mouse_autohide(True)
        self.terminal.connect('child-exited', self._child_exited)
        terminalbox = Gtk.Box()
        terminalbox.pack_start(self.terminal, True, True, 8)
        terminalbox.pack_end(Gtk.Scrollbar(orientation=Gtk.Orientation.VERTICAL, adjustment=self.terminal.get_vadjustment()), False, False, 0)
        left.pack_start(terminalbox, True, True, 8)
        self.terminal_panel = left

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.workspace = Gtk.Stack(hhomogeneous=False, vhomogeneous=False)
        self.workspace.connect('notify::visible-child-name', self._workspace_changed)
        # No row of its own above the work area (the owner, 2026-10-04: [feedback], DREAM-239): the folder's name and New
        # conversation sit in the title bar; the sidebar already says which view this is, so its label is not shown.
        self.workspace_name = Gtk.Button(label=Path(cwd).name or cwd)
        self.workspace_name.get_style_context().add_class('flat')
        self.workspace_name.get_child().set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self.workspace_name.get_child().set_max_width_chars(28)
        self.workspace_name.set_tooltip_text('Show the full workspace path')
        self.workspace_name.connect('clicked', self._show_workspace_path)
        self.workspace_path = cwd
        header.pack_start(self.workspace_name)
        self.view_label = label('Chat', 'muted')
        header.pack_end(button('document-new-symbolic', 'New conversation', lambda _: self.new_session()))

        self.studio_stack = Gtk.Stack(hhomogeneous=False, vhomogeneous=False)
        self.studio = webview(local_only=True)
        # DREAM-445: a file dragged onto the conversation is uploaded to it and shown as an attachment.
        from . import file_drop
        file_drop.watch(self.studio, lambda _view: self.address_info if getattr(self, 'connected', False) else None)
        self.studio.connect('decide-policy', self._studio_policy)
        self.studio.connect('create', self._studio_popup)
        self.studio.connect('load-failed', self._studio_failed)
        self.studio.connect('load-changed', self._studio_loaded)
        self.studio.connect('web-process-terminated', self._studio_terminated)
        self.studio.connect('notify::is-web-process-responsive', self._studio_responsive)
        self._register_startup_actions(self.studio)
        self._register_terminal_folder_picker()
        self.studio_stack.add_named(self.studio, 'web')
        self.welcome = self._welcome()
        welcome_scroll = Gtk.ScrolledWindow()
        welcome_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        welcome_scroll.add(self.welcome)
        self.studio_stack.add_named(welcome_scroll, 'welcome')
        self.workspace.add_titled(self.studio_stack, 'studio', 'Chat')
        self.workspace.add_titled(self.terminal_panel, 'terminal', 'Terminal')
        self.browser = Browser(self.status)
        self.workspace.add_titled(self.browser, 'browser', 'Browser')
        # Studio's authenticated downloads use the same native Save dialog.
        self.studio.get_context().connect('download-started', self.browser._download)
        right.pack_start(self.workspace, True, True, 0)
        body = Gtk.Box()
        self.sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.sidebar.get_style_context().add_class('sidebar')
        self.nav_buttons = {}
        self.nav_labels = []
        for view, title, icon_name in (
                ('home', 'Home', 'go-home-symbolic'),
                ('chat', 'Chat', 'user-available-symbolic'),
                ('agents', 'Agents', 'avatar-default-symbolic'),       # DREAM-780: the saved agents and their settings
                ('nested', 'Lucid Dream', 'view-grid-symbolic'),
                ('deepsleep', 'Factory', 'network-workgroup-symbolic'),
                ('lab', 'Model Lab', 'applications-science-symbolic'),
                ('studio', 'Artifacts', 'applications-graphics-symbolic'),   # the page's view id stays 'studio' (DREAM-235)
                ('projects', 'Projects', 'folder-symbolic'),
                ('skills', 'Skills', 'applications-system-symbolic'),
                ('memory', 'Memories', 'document-open-recent-symbolic'),
                ('sleepwalk', 'Sleepwalk', 'weather-clear-night-symbolic'),
                ('artex', 'ARTEX', 'security-high-symbolic'),          # DREAM-776
                ('bots', 'Bots', 'system-users-symbolic'),
                ('terminal', 'Terminal', 'utilities-terminal-symbolic'),
                ('browser', 'Browser', 'web-browser-symbolic'),
                ('settings', 'Settings', 'emblem-system-symbolic')):
            item = Gtk.Button()
            item.get_style_context().add_class('nav-item')
            item.set_tooltip_text(title)
            item.get_accessible().set_name(title)
            row = Gtk.Box(spacing=12)
            row.pack_start(Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.BUTTON), False, False, 0)
            caption = label(title)
            caption.set_xalign(0)
            row.pack_start(caption, True, True, 0)
            self.nav_labels.append(caption)
            item.add(row)
            item.connect('clicked', lambda _, target=view: self.navigate(target))
            self.sidebar.pack_start(item, False, False, 0)
            self.nav_buttons[view] = item
        self._add_bots_view()
        # Below a divider, panels that open beside the chat: switches, not places (owner, 2026-09-28).
        divider = Gtk.Box()
        divider.get_style_context().add_class('nav-divider')
        self.sidebar.pack_start(divider, False, False, 0)
        self.understand_toggle = Gtk.ToggleButton()
        for name in ('nav-item', 'nav-toggle'):
            self.understand_toggle.get_style_context().add_class(name)
        self.understand_toggle.set_tooltip_text('Understand: show or hide the code map beside the chat')
        self.understand_toggle.get_accessible().set_name('Understand panel')
        row = Gtk.Box(spacing=12)
        row.pack_start(Gtk.Image.new_from_icon_name('view-grid-symbolic', Gtk.IconSize.BUTTON), False, False, 0)
        caption = label('Understand')
        caption.set_xalign(0)
        row.pack_start(caption, True, True, 0)
        self.nav_labels.append(caption)
        self.understand_switch = Gtk.Box(valign=Gtk.Align.CENTER)
        self.understand_switch.get_style_context().add_class('nav-switch')
        self.understand_knob = Gtk.Box(halign=Gtk.Align.START, valign=Gtk.Align.CENTER)
        self.understand_knob.get_style_context().add_class('nav-knob')
        self.understand_switch.pack_start(self.understand_knob, True, True, 0)
        row.pack_end(self.understand_switch, False, False, 0)
        self.nav_labels.append(self.understand_switch)
        self.understand_toggle.add(row)
        self.syncing_understand = False
        self.understand_toggle.connect('toggled', self._understand_toggled)
        self.sidebar.pack_start(self.understand_toggle, False, False, 0)
        # DREAM-739: Auto Sandman, directly under Understand and built the same way. Its leading mark is the
        # information icon: hovering it, or the switch, says what the switch does.
        self.sandman_toggle = Gtk.ToggleButton()
        for name in ('nav-item', 'nav-toggle'):
            self.sandman_toggle.get_style_context().add_class(name)
        self.sandman_toggle.set_tooltip_text(SANDMAN_TIP)
        self.sandman_toggle.get_accessible().set_name('Auto Sandman')
        row = Gtk.Box(spacing=12)
        self.sandman_info = Gtk.Image.new_from_icon_name('dialog-information-symbolic', Gtk.IconSize.BUTTON)
        self.sandman_info.set_tooltip_text(SANDMAN_TIP)
        row.pack_start(self.sandman_info, False, False, 0)
        caption = label('Auto Sandman')
        caption.set_xalign(0)
        row.pack_start(caption, True, True, 0)
        self.nav_labels.append(caption)
        self.sandman_switch = Gtk.Box(valign=Gtk.Align.CENTER)
        self.sandman_switch.get_style_context().add_class('nav-switch')
        self.sandman_knob = Gtk.Box(halign=Gtk.Align.START, valign=Gtk.Align.CENTER)
        self.sandman_knob.get_style_context().add_class('nav-knob')
        self.sandman_switch.pack_start(self.sandman_knob, True, True, 0)
        row.pack_end(self.sandman_switch, False, False, 0)
        self.nav_labels.append(self.sandman_switch)
        self.sandman_toggle.add(row)
        self.syncing_sandman = False
        self.sandman_toggle.connect('toggled', self._sandman_toggled)
        self.sidebar.pack_start(self.sandman_toggle, False, False, 0)
        self._add_frontier_controls()
        self._add_engine_controls()
        sidebar_scroll = Gtk.ScrolledWindow()
        sidebar_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sidebar_scroll.add(self.sidebar)
        body.pack_start(sidebar_scroll, False, False, 0)
        body.pack_start(right, True, True, 0)
        root.pack_start(body, True, True, 0)
        self.connect('size-allocate', self._resize_navigation)

        footer = Gtk.Box(spacing=14)
        footer.get_style_context().add_class('statusbar')
        self.folder = label(Path(cwd).name, 'muted')
        self.folder.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self.folder.set_max_width_chars(35)
        self.folder.set_tooltip_text(cwd)
        footer.pack_start(self.folder, False, False, 0)
        self.status_label = label('Home. Choose an agent when you are ready.', 'muted')
        self.status_label.set_ellipsize(Pango.EllipsizeMode.END)
        footer.pack_start(self.status_label, True, True, 0)
        footer.pack_end(label('F11  Focus', 'muted'), False, False, 0)
        root.pack_end(footer, False, False, 0)
        self.connect('key-press-event', self._keys)
        self.connect('delete-event', self._close)
        self.connect('destroy', self._destroy)
        self.show_all()
        GLib.idle_add(self._opt_out_of_desktop_ping)
        self.onboarding.advanced.hide()
        self.onboarding.reset.hide()
        self.onboarding.mode_box.hide()
        self.onboarding.card.hide()
        self.studio_stack.set_visible_child_name('welcome')
        self.workspace.set_visible_child_name('studio')
        self._highlight_navigation('home')
        self.onboarding.hide()
        self.welcome_description.set_text('Opening Home…')
        self.timer = GLib.timeout_add(700, self._poll)
        self.engine_timer = GLib.timeout_add(3000, self._poll_engine)
        GLib.idle_add(lambda: self._poll_engine() and False)     # once now; the timer repeats it
        if autostart:
            GLib.idle_add(self.start_terminal if self.cli_args else lambda: self._open_startup_view('home') and False)
            # The Bots runner, from this thread (its parent-death signal watches the thread that started it). A
            # window built with autostart=False, the tests' way, starts no process at all.
            self._start_bots_runner()

    def _add_bots_view(self):
        """The Bots page (DREAM-300) in a web view of its own beside Terminal and Browser, behind a waiting screen
        until the runner that serves it answers, and the needs-you dot at the end of its sidebar row."""
        self.bots_discovery = runner_discovery()
        self.bots_runner = None            # the runner process this window started, if any
        self.bots_started_by_us = False
        self.bots_address = None           # (base, token) of the runner the view shows
        self.bots_timer = 0                # the brief-state poll
        self.bots_polling = False
        self._bots_notifications = NotificationTracker()
        self.bots_deadline = 0.0
        self.bots_view = webview(local_only=True)
        self._bots_popups = set()
        self.bots_view.connect('decide-policy', self._bots_policy)
        self.bots_view.connect('create', self._bots_popup)
        self.bots_view.get_context().connect('download-started', self._bots_download)
        self.bots_view.connect('web-process-terminated', lambda *_: self._bots_waiting('The Bots page stopped. Retry.'))
        self.bots_stack = Gtk.Stack(hhomogeneous=False, vhomogeneous=False)
        waiting = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, halign=Gtk.Align.CENTER,
                          valign=Gtk.Align.CENTER)
        self.bots_message = label('Starting Bots…', 'description', xalign=0.5)
        self.bots_message.set_line_wrap(True)
        self.bots_message.set_justify(Gtk.Justification.CENTER)
        waiting.pack_start(self.bots_message, False, False, 0)
        self.bots_retry = Gtk.Button(label='Retry')
        self.bots_retry.set_halign(Gtk.Align.CENTER)
        self.bots_retry.connect('clicked', lambda _: self._start_bots_runner())
        waiting.pack_start(self.bots_retry, False, False, 0)
        self.bots_stack.add_named(waiting, 'waiting')
        self.bots_stack.add_named(self.bots_view, 'web')
        self.workspace.add_titled(self.bots_stack, 'bots', 'Bots')
        self.bots_dot = Gtk.Box(valign=Gtk.Align.CENTER)
        self.bots_dot.get_style_context().add_class('nav-dot')
        self.bots_dot.set_no_show_all(True)
        self.nav_buttons['bots'].get_child().pack_end(self.bots_dot, False, False, 0)

    def _bots_download(self, _context, download):
        download._dream_failed = False
        download.connect('decide-destination', self._bots_destination)

        def failed(item, error):
            item._dream_failed = True
            self.status('Download stopped: ' + error.message)

        download.connect('failed', failed)
        download.connect('finished', lambda item: self.status('Download saved')
                         if item.get_destination() and not item._dream_failed else None)

    def _bots_destination(self, download, suggested):
        # No path is written before the owner's explicit Save response. Native dialogs remain asynchronous.
        name = str(suggested or '').replace('\\', '/').rsplit('/', 1)[-1]
        name = ''.join(c for c in name if ord(c) >= 32 and ord(c) != 127).strip('. ')[:240] or 'download'
        dialog = Gtk.FileChooserDialog(title='Save bot file', transient_for=self, action=Gtk.FileChooserAction.SAVE)
        dialog.add_buttons('Cancel', Gtk.ResponseType.CANCEL, 'Save', Gtk.ResponseType.ACCEPT)
        dialog.set_do_overwrite_confirmation(True)
        dialog.set_current_name(name)

        def response(chooser, answer):
            filename = chooser.get_filename() if answer == Gtk.ResponseType.ACCEPT else None
            if filename:
                download.set_allow_overwrite(True)  # The chooser confirms replacement before this response.
                download.set_destination(Path(filename).as_uri())
            else:
                download._dream_failed = True
                download.cancel()
            chooser.destroy()

        dialog.connect('response', response)
        dialog.show()
        return True

    @staticmethod
    def _bots_external_uri(uri):
        try:
            parsed = urlsplit(uri)
            return (parsed.scheme == 'https' and bool(parsed.hostname) and not parsed.username
                    and not parsed.password and not any(ord(c) < 32 for c in uri))
        except ValueError:
            return False

    def _bots_policy(self, _view, decision, kind):
        if kind not in (WebKit2.PolicyDecisionType.NAVIGATION_ACTION, WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION):
            return False
        action = decision.get_navigation_action()
        uri = action.get_request().get_uri()
        base = self.bots_address[0] if self.bots_address else None
        if base and (uri.startswith(base + '/') or uri.startswith('blob:' + base + '/')):
            return False
        if (kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION and uri == 'about:srcdoc'
                and base and (_view.get_uri() or '').startswith(base + '/')):
            # The trusted Bots page renders bounded, scriptless artifact markup
            # inside an opaque sandbox. Other about: and popup URLs stay blocked.
            return False
        if (kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION and uri == 'about:blank'
                and base and (_view.get_uri() or '').startswith(base + '/') and action.is_user_gesture()):
            return False
        decision.ignore()
        if action.is_user_gesture() and DreamWindow._bots_external_uri(uri):
            self._open_in_default_browser(uri)
        return True

    def _bots_popup(self, view, action):
        # A sign-in click reserves about:blank before awaiting its authenticated local request.
        # Its first HTTPS navigation leaves the app; this hidden related view never loads the provider.
        base = self.bots_address[0] if self.bots_address else None
        if not base or not (view.get_uri() or '').startswith(base + '/') or not action.is_user_gesture():
            return None
        uri = action.get_request().get_uri()
        if DreamWindow._bots_external_uri(uri):
            self._open_in_default_browser(uri)
            return None
        if uri != 'about:blank':
            return None
        popup = WebKit2.WebView.new_with_related_view(view)
        self._bots_popups.add(popup)

        def close(*_):
            if popup in self._bots_popups:
                self._bots_popups.remove(popup)
                popup.destroy()
            return False

        def policy(_popup, decision, kind):
            if kind not in (WebKit2.PolicyDecisionType.NAVIGATION_ACTION, WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION):
                return False
            target = decision.get_navigation_action().get_request().get_uri()
            if target == 'about:blank':
                return False
            decision.ignore()
            if popup in self._bots_popups and DreamWindow._bots_external_uri(target):
                self._open_in_default_browser(target)
            GLib.idle_add(close)
            return True

        popup.connect('decide-policy', policy)
        popup.connect('close', close)
        GLib.timeout_add_seconds(45, close)
        return popup

    def _resize_navigation(self, _widget, allocation):
        compact = allocation.width < 1000
        for caption in self.nav_labels:
            caption.set_visible(not compact)
        self._layout_deepsleep_toolbar(allocation.width)

    def _highlight_navigation(self, view):
        if not hasattr(self, 'nav_buttons'):
            return
        for name, item in self.nav_buttons.items():
            context = item.get_style_context()
            context.add_class('selected') if name == view else context.remove_class('selected')
        self.view_label.set_text({'optimizer': 'Prompt Optimizer', 'studio': 'Artifacts', 'artex': 'ARTEX', 'lab': 'Model Lab'}.get(view) or view.title())
        if hasattr(self, 'ds_header'):
            self.ds_header.set_visible(view == 'deepsleep')
            if view != 'deepsleep':
                self.ds_binding = None
                self.ds_header.set_sensitive(False)

    def _workspace_changed(self, *_):
        name = self.workspace.get_visible_child_name()
        self._highlight_navigation(self.native_view if name in ('studio', 'startup-settings') else name or 'home')

    def _show_workspace_path(self, _button):
        popover = Gtk.Popover.new(self.workspace_name)
        path = label(self.workspace_path, 'description')
        path.set_selectable(True)
        path.set_line_wrap(True)
        path.set_max_width_chars(50)
        path.set_margin_start(16)
        path.set_margin_end(16)
        path.set_margin_top(12)
        path.set_margin_bottom(12)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        content.pack_start(path, False, False, 0)
        help_text = label('Chat and Lucid use this repository. A terminal cd changes only that terminal.', 'description')
        help_text.set_line_wrap(True)
        help_text.set_max_width_chars(45)
        content.pack_start(help_text, False, False, 0)
        def choose(view):
            popover.popdown()
            if self.running:
                self.navigate(view)
            else:
                self.open_setup(focus_workspace=True)
        for title, view in [('Switch Chat/Lucid repository', 'projects'),
                            ('Parallel sessions in Factory', 'deepsleep')]:
            action = Gtk.Button.new_with_label(title)
            action.connect('clicked', lambda _button, target=view: choose(target))
            content.pack_start(action, False, False, 0)
        popover.add(content)
        popover.show_all()
        popover.popup()

    def _understand_toggled(self, button):
        on = button.get_active()
        self.understand_knob.set_halign(Gtk.Align.END if on else Gtk.Align.START)
        if not self.syncing_understand:
            self.navigate('understand')

    def _show_understand_state(self, is_open):
        """The page says whether the panel is open (it can also be closed from inside); the switch follows it."""
        if self.understand_toggle.get_active() != is_open:
            self.syncing_understand = True
            self.understand_toggle.set_active(is_open)
            self.syncing_understand = False

    def _sandman_toggled(self, button):
        on = button.get_active()
        self.sandman_knob.set_halign(Gtk.Align.END if on else Gtk.Align.START)
        if not self.syncing_sandman:
            self._set_auto_sandman(on)

    def _set_auto_sandman(self, on):
        """The owner's click: the page saves it, with the same call its own rail and its Settings tab make. With no
        conversation's page to tell, the switch goes back: it never shows a choice that was not saved."""
        if not self._trusted_studio_document():
            self._show_sandman_state(not on)
            self.status('Start a conversation to change Auto Sandman.')
            return False
        self.studio.run_javascript('window.DreamSandman && window.DreamSandman.setAuto(' + ('true' if on else 'false') + ');',
                                   None, None, None)
        return True

    def _show_sandman_state(self, auto):
        """The page says whether Auto Sandman is on (Settings and the terminal can change it too); the switch follows it."""
        if self.sandman_toggle.get_active() != auto:
            self.syncing_sandman = True
            self.sandman_toggle.set_active(auto)
            self.syncing_sandman = False

    def _add_deepsleep_toolbar(self, header):
        self.ds_binding = None
        self.ds_snapshot = {}
        self.ds_reading = False
        self.ds_syncing = False
        self.ds_controls = {}
        self.ds_header = Gtk.Box(spacing=4)
        self.ds_header.set_no_show_all(True)
        self.ds_inline = Gtk.Box(spacing=4)
        self.ds_more = Gtk.MenuButton(label='Controls')
        self.ds_more.set_tooltip_text('Factory workspace controls')
        self.ds_more.set_no_show_all(True)
        self.ds_popup = Gtk.Popover.new(self.ds_more)
        self.ds_overflow = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.ds_overflow.set_border_width(10)
        self.ds_popup.add(self.ds_overflow)
        self.ds_more.set_popover(self.ds_popup)
        self.ds_header.pack_start(self.ds_inline, False, False, 0)
        self.ds_header.pack_start(self.ds_more, False, False, 0)
        for key, title in (('add', 'Add terminal'), ('node', 'Add node'), ('templates', 'Templates'),
                           ('tile', 'Arrange'), ('group', 'Group task'),
                           ('connections', 'Message board'), ('preview', 'Preview'),
                           ('menu', 'Workspace menu')):
            if key in TOOLBAR_SELECTS:
                widget = Gtk.ComboBoxText()
                for cell in widget.get_cells():
                    cell.set_property('ellipsize', Pango.EllipsizeMode.END)
                    cell.set_property('max-width-chars', 14)
                widget.connect('changed', lambda item, control=key: self._deepsleep_action(control, item.get_active_id()))
            elif key in TOOLBAR_INPUTS:
                widget = Gtk.Entry(placeholder_text='Terminal name (optional)')
                widget.set_max_length(100)
                widget.set_width_chars(10)
                widget.set_max_width_chars(14)
                widget.connect('changed', lambda item, control=key: self._deepsleep_action(control, item.get_text()))
            else:
                widget = Gtk.Button(label=title)
                widget.connect('clicked', lambda _, control=key: self._deepsleep_action(control))
            widget.set_tooltip_text(title)
            widget.get_accessible().set_name('Factory ' + title)
            widget.set_sensitive(False)
            self.ds_controls[key] = widget
        self._layout_deepsleep_toolbar(1600)
        header.set_custom_title(self.ds_header)

    def _layout_deepsleep_toolbar(self, width):
        if not hasattr(self, 'ds_header'):
            return
        compact = width < 1300
        wide = width >= 1850
        more_label = self.ds_more.get_child()
        more_label.show()
        for key, widget in self.ds_controls.items():
            destination = self.ds_inline if wide or (not compact and key in ('add', 'node', 'templates')) else self.ds_overflow
            if widget.get_parent() is not destination:
                if widget.get_parent():
                    widget.get_parent().remove(widget)
                destination.pack_start(widget, False, False, 0)
            widget.show()
        self.ds_inline.show()
        self.ds_more.set_visible(not wide)
        self.ds_overflow.show()

    def _deepsleep_binding(self):
        return (self.address_info, self.session_id, self.workspace_path)

    def _deepsleep_action(self, control, value=None):
        if (self.ds_syncing or control not in TOOLBAR_SELECTS | TOOLBAR_INPUTS | TOOLBAR_BUTTONS
                or self.ds_binding != self._deepsleep_binding()
                or self.native_view != 'deepsleep' or self.workspace.get_visible_child_name() != 'studio'
                or not self._trusted_studio_document()):
            return False
        item = self.ds_snapshot.get(control)
        if not item or item['disabled']:
            return False
        payload = {'session_id': self.session_id, 'workspace': self.workspace_path, 'control': control}
        if control in TOOLBAR_SELECTS:
            if not isinstance(value, str) or not any(option['value'] == value and not option['disabled'] for option in item['options']):
                return False
            payload['value'] = value
        elif control in TOOLBAR_INPUTS:
            if not isinstance(value, str) or len(value) > 100:
                return False
            payload['value'] = value
        elif value is not None:
            return False
        self.studio.run_javascript('window.DreamDeepSleepToolbar?.dispatch(' + json.dumps(payload) + ')', None, None, None)
        return True

    def _sync_deepsleep_toolbar(self):
        if not hasattr(self, 'ds_header'):
            return
        ready = (self.native_view == 'deepsleep' and self.workspace.get_visible_child_name() == 'studio'
                 and self._trusted_studio_document())
        if not ready:
            self.ds_binding = None
            self.ds_header.set_sensitive(False)
            return
        if self.ds_reading:
            return
        self.ds_reading = True
        self.studio.run_javascript('JSON.stringify(window.DreamDeepSleepToolbar?.state() || null)',
                                   None, self._deepsleep_state_read, self._deepsleep_binding())

    def _deepsleep_state_read(self, view, result, binding):
        self.ds_reading = False
        try:
            raw = view.run_javascript_finish(result).get_js_value().to_string()
        except GLib.Error:
            return
        if (binding != self._deepsleep_binding() or self.native_view != 'deepsleep'
                or self.workspace.get_visible_child_name() != 'studio' or not self._trusted_studio_document()):
            return
        state = toolbar_state(raw, self.session_id, self.workspace_path)
        if state is None:
            self.ds_binding = None
            self.ds_header.set_sensitive(False)
            return
        self.ds_syncing = True
        try:
            for key, widget in self.ds_controls.items():
                item = state['controls'].get(key)
                widget.set_sensitive(bool(item) and not item['disabled'])
                widget.set_visible(bool(item))
                if not item:
                    continue
                if key in TOOLBAR_SELECTS:
                    if self.ds_snapshot.get(key, {}).get('options') != item['options']:
                        widget.remove_all()
                        for option in item['options']:
                            widget.append(option['value'], option['label'])
                    if widget.get_active_id() != item['value']:
                        widget.set_active_id(item['value'])
                elif key in TOOLBAR_INPUTS:
                    if not widget.is_focus() and widget.get_text() != item['value']:
                        widget.set_text(item['value'])
                elif item.get('pressed'):
                    widget.get_style_context().add_class('suggested-action')
                else:
                    widget.get_style_context().remove_class('suggested-action')
            self.ds_snapshot = state['controls']
            self.ds_binding = binding
            self.ds_header.set_sensitive(True)
        finally:
            self.ds_syncing = False

    def _add_frontier_controls(self):
        self.frontier_buttons, self.frontier_knobs, self.frontier_logins = {}, {}, {}
        self.frontier_users = {}
        self.syncing_frontiers = False
        self.frontier_message = ''
        for key, title in (('anthropic', 'Claude'), ('grok', 'Grok'), ('antigravity', 'Gemini'), ('codex', 'Codex')):
            group = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            group.set_margin_top(5)
            group.set_margin_bottom(5)
            pill = Gtk.Button()
            pill.get_style_context().add_class('frontier-pill')
            pill.get_accessible().set_name('Sign in to ' + title)
            pill.set_tooltip_text('Sign in to ' + title + ' · account not checked')
            pill.set_sensitive(True)
            content = Gtk.Box(spacing=9)
            logo_name = {'anthropic': 'claude', 'antigravity': 'gemini'}.get(key, key)
            logo = Gtk.Image()
            from gi.repository import GdkPixbuf
            logo_path = HERE.parent / 'gui' / 'static' / 'provider-logos' / (logo_name + '.svg')
            if logo_path.is_file():
                logo.set_from_pixbuf(GdkPixbuf.Pixbuf.new_from_file_at_scale(str(logo_path), 20, 20, True))
            logo.set_size_request(20, 20)
            content.pack_start(logo, False, False, 0)
            caption = label(title)
            caption.set_xalign(0)
            content.pack_start(caption, True, True, 0)
            dot = label('●')
            dot.get_style_context().add_class('account-unknown')
            content.pack_end(dot, False, False, 0)
            pill.add(content)
            pill.connect('clicked', lambda _, provider=key: self._frontier_action('login', provider))
            username = label('', 'frontier-user')
            username.set_xalign(0)
            username.set_ellipsize(Pango.EllipsizeMode.END)
            username.set_max_width_chars(20)
            username.set_no_show_all(True)
            group.pack_start(pill, False, False, 0)
            group.pack_start(username, False, False, 0)
            self.sidebar.pack_start(group, False, False, 0)
            # Provider names remain visible; account identity never changes geometry.
            self.frontier_buttons[key] = self.frontier_logins[key] = pill
            self.frontier_knobs[key] = dot
            self.frontier_users[key] = username

    def _add_engine_controls(self):
        """Unload model and Load model under the provider pills (the owner, 2026-10-10): switch the local model in
        the middle of a build without closing Dream and every terminal with it."""
        self.engine_model = None
        self.engine_busy = None             # what the sidebar says while an unload or a load runs
        self.engine_polling = False
        self.engine_loader = None           # the running `startup load` process
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.get_style_context().add_class('engine-controls')
        box.set_margin_top(10)
        self.engine_label = label('Local model: checking…', 'engine-state')
        self.engine_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.engine_label.set_max_width_chars(24)
        box.pack_start(self.engine_label, False, False, 0)
        self.unload_button = Gtk.Button(label='Unload model')
        self.load_button = Gtk.Button(label='Load model')
        for widget, action in ((self.unload_button, self._unload_clicked), (self.load_button, self._load_clicked)):
            widget.get_style_context().add_class('engine-button')
            widget.get_accessible().set_name(widget.get_label())
            widget.set_sensitive(False)
            widget.connect('clicked', action)
            box.pack_start(widget, False, False, 0)
        self.sidebar.pack_start(box, False, False, 0)

    def _poll_engine(self):
        if self.stopped:
            return False
        if not self.engine_polling:
            self.engine_polling = True
            def work():
                model = engine_controls.served_model()
                GLib.idle_add(self._engine_polled, model)
            threading.Thread(target=work, daemon=True).start()
        return True

    def _engine_polled(self, model):
        self.engine_polling = False
        if not self.stopped:
            self.engine_model = model
            self._show_engine_state()
        return False

    def _show_engine_state(self):
        shown = engine_controls.buttons(self.engine_model, busy=self.engine_busy, session_running=self.running)
        self.engine_label.set_text(shown['text'])
        self.engine_label.set_tooltip_text(shown['text'])
        self.unload_button.set_sensitive(shown['unload'])
        self.unload_button.set_tooltip_text(shown['unload_tip'])
        can_choose = not self.engine_busy and not self.engine_model
        self.load_button.set_sensitive(can_choose)
        self.load_button.set_tooltip_text('Choose a local model. Nothing loads until you confirm.'
                                          if can_choose else shown['load_tip'])

    def _unload_clicked(self, _button):
        model = self.engine_model
        if not model or self.engine_busy:
            return
        dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
                                   buttons=Gtk.ButtonsType.NONE, text=f'Unload {model}?')
        dialog.format_secondary_text('Its GPU memory is freed. A local terminal in the middle of a reply stops; every '
                                     'terminal stays open. Use Load model to choose the next model.')
        dialog.add_buttons('Keep it loaded', Gtk.ResponseType.CANCEL, 'Unload model', Gtk.ResponseType.ACCEPT)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        response = dialog.run()
        dialog.destroy()
        if response != Gtk.ResponseType.ACCEPT:
            return
        self.engine_busy = f'Unloading {model}…'
        self._show_engine_state()
        self.status(f'Unloading {model}… Dream asks the engine to stop and waits for it.')
        def work():
            try:
                done = subprocess.run(engine_controls.unload_command(self.python), cwd=self.cwd, env=self.child_env(),
                                      capture_output=True, text=True, timeout=180)
                message = engine_controls.unload_result(done.returncode, done.stdout, done.stderr)
            except Exception as exc:
                message = f'Unload did not finish: {exc}'
            GLib.idle_add(self._engine_step_done, message)
        threading.Thread(target=work, daemon=True).start()

    def _engine_step_done(self, message):
        self.engine_busy = None
        if not self.stopped:
            self.status(message)
            self._show_engine_state()
            self._poll_engine()
        return False

    def _load_clicked(self, _button):
        if self.engine_model or self.engine_busy:
            return False
        return self.open_setup(local_only=True)

    def open_setup(self, *, local_only=False, focus_workspace=False):
        """Open the one chooser; selection and navigation never start a session."""
        if self.engine_busy or self.engine_loader is not None:
            self.status('Wait for the current model operation to finish.')
            return False
        if self.running and not local_only:
            if focus_workspace:
                self.navigate('projects')
                self.status('Projects switches the idle main session. Use Factory for parallel sessions in other repositories.')
                return True
            self.status('A conversation is already open. Choose its agent in Chat; use Projects to change repository or Factory for parallel sessions.')
            return False
        self.setup_return_view = self.native_view if self.native_view in WEB_VIEWS else 'home'
        self.native_view = 'home'
        self.workspace.set_visible_child_name('studio')
        self._highlight_navigation('home')
        self.studio_stack.set_visible_child_name('welcome')
        self.welcome_title.set_text('')
        self.welcome_description.set_text('')
        self.startup_retry.hide()
        self.onboarding.show()
        self.onboarding.set_load_only(local_only)
        self.onboarding.set_running(False)
        self.onboarding.begin_selection()
        self.onboarding.load_catalog()
        (self.onboarding.folder if focus_workspace else self.onboarding.engines).grab_focus()
        return True

    def cancel_setup(self):
        if self.engine_loader is not None or (self.running and not self.connected):
            self.status('Setup is still running. Use the current status before leaving.')
            return False
        self.onboarding.serial += 1  # ignore a late catalog/metadata response after leaving
        self.onboarding.spinner.stop()
        return self.navigate(self.setup_return_view)

    def _close_model_loader(self):
        if not self.onboarding.load_only or self.engine_loader is not None:
            return
        self.onboarding.set_load_only(False)
        self.onboarding.set_running(self.running)
        if self.connected:
            self.studio_stack.set_visible_child_name('web')

    def load_model(self, request):
        """Load a local model for the open session and its terminals (Onboarding.launch in load-only mode)."""
        if self.engine_loader is not None or self.engine_model:
            return
        request_path = Path(self.private.name) / engine_controls.LOAD_REQUEST
        status_path = Path(self.private.name) / engine_controls.LOAD_STATUS
        request_path.write_text(json.dumps(request))
        request_path.chmod(0o600)
        status_path.unlink(missing_ok=True)
        try:
            self.engine_loader = register_window_helper('loader', subprocess.Popen(
                engine_controls.load_command(self.python, str(request_path), str(status_path)), cwd=self.cwd,
                env=self.child_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True), signal.SIGINT)
        except OSError as exc:
            self.onboarding.message.set_text(f'Could not start loading: {exc}')
            return
        self.engine_busy = 'Loading a model…'
        self._show_engine_state()
        self.onboarding.set_running(True)
        self.onboarding.message.set_text('Loading the model. Large models can take several minutes.')
        loader = self.engine_loader
        def wait():
            with loader.stderr as errors:
                error = errors.read()
            GLib.idle_add(self._load_finished, loader, loader.wait(), error)
        threading.Thread(target=wait, daemon=True).start()
        GLib.timeout_add(1000, self._load_progress, loader, status_path)

    def _load_progress(self, loader, status_path):
        if self.stopped or self.engine_loader is not loader:
            return False
        shown = engine_controls.load_status(status_path)
        if shown:
            self.onboarding.message.set_text(shown[1])
            self.status(shown[1])
        return True

    def _load_finished(self, loader, returncode, error):
        unregister_window_helper('loader', loader)
        if self.stopped or self.engine_loader is not loader:
            return False
        self.engine_loader = None
        self.engine_busy = None
        shown = engine_controls.load_status(Path(self.private.name) / engine_controls.LOAD_STATUS)
        message = shown[1] if shown else (error.strip()[-400:] or f'Loading ended with exit status {returncode}.')
        self.status(message)
        if returncode == 0:
            self._close_model_loader()
        else:
            self.onboarding.set_running(False)
            self.onboarding.message.set_text(message)
        self._show_engine_state()
        self._poll_engine()
        return False

    def open_accounts(self):
        """One shared account screen, usable before or during a conversation."""
        if self._trusted_studio_document():
            self.workspace.set_visible_child_name('studio')
            self.studio_stack.set_visible_child_name('web')
            self.studio.run_javascript("window.DreamAccounts?.open();", None, None, None)
            self.native_view = 'settings'
            self._highlight_navigation('settings')
            return True
        self._accounts_requested = True
        return self._open_startup_settings()

    def _frontier_action(self, action, key, enabled=None):
        if key not in self.frontier_buttons or action != 'login':
            return False
        return self.open_accounts()

    def _terminal_proof_expired(self, key, status):
        timers = getattr(self, 'frontier_terminal_timers', None)
        if isinstance(timers, dict):
            timers.pop(key, None)
        dot = self.frontier_knobs[key].get_style_context()
        if dot.has_class('account-green'):
            dot.remove_class('account-green')
            dot.add_class('account-red' if status in ('signed_out', 'unavailable') else 'account-unknown')
        return False

    def _show_frontier_state(self, state):
        if not isinstance(state, dict) or not isinstance(state.get('controls'), dict):
            return
        for key, pill in self.frontier_buttons.items():
            value = state['controls'].get(key, {})
            # DREAM-684: green for Dream's own sign-in, or while the provider's own Factory terminal is working
            signed_in = value.get('signed_in') is True or value.get('terminal') is True
            pill.set_sensitive(state.get('loginBusy') is not True)
            dot = self.frontier_knobs[key].get_style_context()
            for name in ('account-red', 'account-green', 'account-unknown'):
                dot.remove_class(name)
            status = value.get('status')
            dot.add_class('account-green' if signed_in else
                          'account-red' if status in ('signed_out', 'unavailable') else 'account-unknown')
            # DREAM-688: the page is not sampled while a native view is showing, so a terminal proof this light
            # shows gets its own one-shot expiry; any newer state replaces it.
            timers = getattr(self, 'frontier_terminal_timers', None)
            if not isinstance(timers, dict):
                timers = self.frontier_terminal_timers = {}
            if key in timers:
                GLib.source_remove(timers.pop(key))
            expires = value.get('terminal_expires')
            if (value.get('terminal') is True and value.get('signed_in') is not True
                    and isinstance(expires, (int, float)) and not isinstance(expires, bool) and 0 < expires <= 900):
                timers[key] = GLib.timeout_add_seconds(int(expires) + 1, self._terminal_proof_expired, key, status)
            title = value.get('title')
            if isinstance(title, str):
                pill.set_tooltip_text(title[:500])
            username = value.get('username')
            self.frontier_users[key].set_text('')
            self.frontier_users[key].hide()
            if signed_in and isinstance(username, str) and username:
                pill.set_tooltip_text((title[:500] if isinstance(title, str) else key) + ' · ' + username[:200])
        message = state.get('message')
        if isinstance(message, str) and message != self.frontier_message:
            self.frontier_message = message
            if message:
                self.status(message[:1500])

    def navigate(self, view):
        """Select a known surface without launching a task or changing its workspace."""
        if view not in WEB_VIEWS and view not in ('terminal', 'browser', 'bots'):
            return False
        if view in WEB_VIEWS and not self.running and not self.connected:
            self._close_model_loader()
            return self._open_startup_view(view if view in ('home', 'chat', 'settings') else 'home')
        self._close_model_loader()          # leaving the model selector the sidebar opened, without loading
        if view in ('terminal', 'browser'):
            self.workspace.set_visible_child_name(view)
            (self.terminal if view == 'terminal' else self.browser.view).grab_focus()
        elif view == 'bots':
            self.workspace.set_visible_child_name('bots')
            self._highlight_navigation('bots')
            self.bots_view.grab_focus()
        elif view == 'optimizer':
            self.workspace.set_visible_child_name('studio')
            self._dispatch_view('optimizer')
        elif view == 'understand':
            # A switch, not a page: the page opens or closes the panel beside the chat and keeps its own view.
            self.workspace.set_visible_child_name('studio')
            self._dispatch_view('understand')
        else:
            self.native_view = view
            self.workspace.set_visible_child_name('studio')
            self._highlight_navigation(view)
            if self.connected:
                self.studio_stack.set_visible_child_name('web')
            self._dispatch_view()
        return True

    def _open_startup_settings(self):
        return self._open_startup_view('settings')

    def _register_terminal_folder_picker(self):
        self._terminal_folder_pick = None
        self._terminal_folder_epoch = 0
        manager = self.studio.get_user_content_manager()
        manager.register_script_message_handler('dreamChooseTerminalFolder')
        manager.connect('script-message-received::dreamChooseTerminalFolder',
                        lambda _manager, result: self._choose_terminal_folder(self.studio, result))
        self.studio.connect('load-changed', self._terminal_folder_navigation)

    def _terminal_folder_navigation(self, _view, event):
        if event != WebKit2.LoadEvent.STARTED:
            return
        self._terminal_folder_epoch += 1
        pending, self._terminal_folder_pick = self._terminal_folder_pick, None
        if pending:
            pending['dialog'].destroy()

    def _choose_terminal_folder(self, view, result):
        """Select one folder for a draft terminal; never changes any session's cwd."""
        def trusted():
            return (view is self.studio and self._trusted_studio_document()
                    and self.workspace.get_visible_child_name() == 'studio'
                    and self.studio_stack.get_visible_child_name() == 'web')

        if not trusted():
            return False
        try:
            value = result.get_js_value()
            raw = value.to_string() if value.is_string() else ''
            if len(raw) > 8192:
                return False
            request = json.loads(raw)
            if not isinstance(request, dict):
                return False
            request_id, initial = request.get('request_id'), request.get('folder')
            if (not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_:-]{1,128}', request_id)
                    or not isinstance(initial, str) or len(initial) > 4096 or '\0' in initial):
                return False
        except (GLib.Error, AttributeError, ValueError):
            return False
        if self._terminal_folder_pick:
            self._terminal_folder_pick['dialog'].present()
            return False

        uri, epoch = view.get_uri(), self._terminal_folder_epoch
        dialog = None

        def deliver(folder, error=None):
            if not trusted() or view.get_uri() != uri or self._terminal_folder_epoch != epoch:
                return
            detail = {'request_id': request_id, 'folder': folder}
            if error:
                detail['error'] = error
            try:
                view.run_javascript("window.dispatchEvent(new CustomEvent('dream:terminal-folder-picked',"
                                    "{detail:" + json.dumps(detail) + '}));', None, None, None)
            except GLib.Error:
                pass  # A document which vanished cannot receive the result.

        try:
            dialog = Gtk.FileChooserDialog(title='Choose terminal repository', transient_for=self,
                                           modal=True, action=Gtk.FileChooserAction.SELECT_FOLDER)
            dialog.add_buttons('Cancel', Gtk.ResponseType.CANCEL, 'Choose folder', Gtk.ResponseType.ACCEPT)
            dialog.set_local_only(True)
            dialog.set_create_folders(False)
            if initial and Path(initial).is_absolute() and Path(initial).is_dir():
                dialog.set_current_folder(initial)
            pending = {'dialog': dialog, 'request_id': request_id}
            self._terminal_folder_pick = pending

            def response(chooser, answer):
                current = self._terminal_folder_pick is pending
                if current:
                    self._terminal_folder_pick = None
                try:
                    if not current:
                        return
                    folder = chooser.get_filename() if answer == Gtk.ResponseType.ACCEPT else None
                    if folder and (not Path(folder).is_absolute() or not Path(folder).is_dir()):
                        deliver(None, 'That folder is no longer available. Choose another folder.')
                    else:
                        deliver(folder)
                except (GLib.Error, OSError, ValueError):
                    deliver(None, 'The folder could not be selected. Try browsing again.')
                finally:
                    chooser.destroy()

            dialog.connect('response', response)
            dialog.show()
        except (GLib.Error, OSError, ValueError):
            self._terminal_folder_pick = None
            if dialog is not None:
                dialog.destroy()
            deliver(None, 'The folder browser could not open. Try again or enter a folder path.')
            return False
        return True

    def _register_startup_actions(self, view):
        manager = view.get_user_content_manager()
        manager.register_script_message_handler('dreamStartupAction')
        manager.connect('script-message-received::dreamStartupAction',
                        lambda _manager, result: self._startup_action(view, result))

    def _trusted_startup_document(self, view):
        if view is not self.settings_view or not self.settings_address:
            return False
        base, token = self.settings_address
        url = urlsplit(view.get_uri() or '')
        return (url.scheme + '://' + url.netloc == base and url.path == '/'
                and parse_qs(url.fragment).get('token') == [token])

    def _startup_action(self, view, result):
        visible = self.workspace.get_visible_child_name()
        trusted = ((visible == 'startup-settings' and self._trusted_startup_document(view))
                   or (visible == 'studio' and self.studio_stack.get_visible_child_name() == 'web'
                       and view is self.studio and self._trusted_studio_document()))
        if not trusted:
            return False
        try:
            value = result.get_js_value()
            action = value.to_string() if value.is_string() else ''
        except (GLib.Error, AttributeError):
            return False
        if action == 'load-model':
            return self._load_clicked(None)
        if action in ('setup', 'workspace'):
            return self.open_setup(focus_workspace=action == 'workspace')
        return False

    def _open_startup_view(self, destination='home'):
        """Reuse the model-free helper for Home, Chat and Settings before a session."""
        if destination not in ('home', 'chat', 'settings'):
            return False
        self.startup_view = destination
        self.native_view = destination
        self.onboarding.hide()
        self.startup_retry.hide()
        if self.settings_view is None:
            self.settings_view = webview()
            manager = self.settings_view.get_user_content_manager()
            manager.register_script_message_handler('dreamSettingsClose')
            manager.connect('script-message-received::dreamSettingsClose',
                            lambda *_: self.navigate('home') if not self.running else None)
            self._register_startup_actions(self.settings_view)
            self.settings_view.connect('load-changed', self._startup_settings_loaded)
            self.settings_view.connect('load-failed', self._startup_failed)
            self.settings_view.connect('create', self._studio_popup)
            self.settings_view.connect('decide-policy', self._startup_settings_policy)
            self.workspace.add_named(self.settings_view, 'startup-settings')
            self.settings_view.show()
        self._highlight_navigation(destination)
        self.workspace.set_visible_child_name('startup-settings')
        process = self.settings_process
        if process is not None and process.poll() is None:
            if self.settings_address and (self.startup_failed or not self._trusted_startup_document(self.settings_view)):
                base, token = self.settings_address
                self.settings_view.load_uri(base+'/?companion=1&startup=1&view='+destination+'#token='+token)
            else:
                self._startup_settings_loaded(self.settings_view, WebKit2.LoadEvent.FINISHED)
            return True
        self.settings_address = None
        self.settings_view.load_uri('about:blank')
        address = Path(self.private.name) / 'settings-address.json'
        address.unlink(missing_ok=True)
        error_path = Path(self.private.name) / 'settings-errors.log'
        try:
            with error_path.open('ab') as errors:
                self.settings_process = register_window_helper('home', subprocess.Popen(
                    [self.python, '-m', 'dream.gui.settings_app', '--address', str(address),
                     '--workspace', self.cwd, '--startup'], cwd=self.cwd, env=self.child_env(),
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors))
        except OSError:
            self._startup_error('Home could not start. Retry or use Load model in the sidebar.')
            return False
        self.status('Opening workspace. No model is being loaded.')
        started = time.monotonic()
        process = self.settings_process
        def ready():
            if self.stopped or self.settings_process is not process:
                self.settings_timer = None
                return False
            if process.poll() is not None or time.monotonic() - started > 15:
                self._startup_error('Home could not connect. Retry or use Load model in the sidebar.')
                if process.poll() is None:
                    process.terminate()
                self.settings_timer = None
                return False
            try:
                if address.stat().st_size > 8192:
                    raise ValueError('Oversize Settings address')
                data = json.loads(address.read_text())
                url = urlsplit(data['url'])
                token = data['token']
                if (data['pid'] != process.pid or url.scheme != 'http' or url.hostname != '127.0.0.1'
                        or not url.port or url.username or url.password or url.path not in ('','/')
                        or url.query or url.fragment or not isinstance(token,str) or not re.fullmatch(r'[A-Za-z0-9_-]{40,128}', token)):
                    raise ValueError('Invalid Settings address')
                self.settings_address = (f'http://127.0.0.1:{url.port}', token)
            except (OSError, ValueError, KeyError, TypeError):
                return True
            base, token = self.settings_address
            self.settings_view.load_uri(base+'/?companion=1&startup=1&view='+self.startup_view+'#token='+token)
            self.settings_timer = None
            self.status('Choose an agent from Home or load a local model when you are ready.')
            return False
        self.settings_timer = GLib.timeout_add(100, ready)
        return True

    def _startup_error(self, message):
        self.status(message)
        if self.workspace.get_visible_child_name() == 'startup-settings':
            self.workspace.set_visible_child_name('studio')
            self.studio_stack.set_visible_child_name('welcome')
            self.onboarding.hide()
            self.welcome_description.set_text(message)
            self.startup_retry.show()

    def _startup_failed(self, _view, _event, _uri, error):
        if not error.matches(WebKit2.NetworkError.quark(), WebKit2.NetworkError.CANCELLED):
            self.startup_failed = True
            self._startup_error('Home could not load. Retry or use Load model in the sidebar.')
        return True

    def _startup_settings_loaded(self, view, event):
        if event != WebKit2.LoadEvent.FINISHED or not self.settings_address:
            return
        if not self._trusted_startup_document(view):
            return
        self.startup_failed = False
        script = ("document.documentElement.classList.add('dream-native');"
                  "window.DreamWorkspace?.navigate(" + json.dumps(self.startup_view) + ");")
        if self._accounts_requested:
            script += "window.DreamAccounts?.open();"
            self._accounts_requested = False
        view.run_javascript(script, None, None, None)

    def _sync_startup_view(self):
        if (self.reading_startup_view or self.workspace.get_visible_child_name() != 'startup-settings'
                or not self._trusted_startup_document(self.settings_view)):
            return
        self.reading_startup_view = True
        self.settings_view.run_javascript(
            "(document.documentElement.dataset.dreamView || '') + '|' + "
            "JSON.stringify(window.DreamFrontiers ? window.DreamFrontiers.state() : null)",
            None, self._startup_view_read, (self.settings_address, self.native_view))

    def _startup_view_read(self, view, result, binding):
        self.reading_startup_view = False
        if (binding != (self.settings_address, self.native_view)
                or self.workspace.get_visible_child_name() != 'startup-settings'
                or not self._trusted_startup_document(view)):
            return
        try:
            name, _, accounts = view.run_javascript_finish(result).get_js_value().to_string().partition('|')
            if accounts:
                self._show_frontier_state(json.loads(accounts))
        except (GLib.Error, ValueError, TypeError):
            return
        if name in ('home', 'chat', 'settings'):
            self.native_view = self.startup_view = name
            self._highlight_navigation(name)

    def _trusted_studio_document(self):
        if not self.address_info or not self.connected:
            return False
        base, token = self.address_info
        uri = urlsplit(self.studio.get_uri() or '')
        trusted = urlsplit(base)
        return (uri.scheme == trusted.scheme and uri.netloc == trusted.netloc and uri.path == '/'
                and parse_qs(uri.fragment).get('token') == [token])

    def _dispatch_view(self, view=None):
        view = view or self.native_view
        if not self._trusted_studio_document() or view not in WEB_VIEWS:
            return False
        payload = json.dumps({'view': view, 'session_id': self.session_id})
        self.studio.run_javascript(
            "document.documentElement.classList.add('dream-native');"
            "document.documentElement.dataset.nativeSession = " + json.dumps(self.session_id) + ";"
            "window.dispatchEvent(new CustomEvent('dream:navigate', {detail:" + payload + "}));",
            None, None, None)
        return True

    def _sync_web_view(self):
        self._sync_deepsleep_toolbar()
        from .preview_capture import sync_preview_capture
        sync_preview_capture(self)
        if (self.reading_web_view or self.workspace.get_visible_child_name() != 'studio'
                or not self._trusted_studio_document()):
            return
        self.reading_web_view = True
        self.studio.run_javascript("(document.documentElement.dataset.dreamView || '') + '|' + "
                                   "(window.DreamUnderstand && window.DreamUnderstand.isOpen() ? '1' : '0') + "
                                   # DREAM-739: ",1" or ",0" after it once the page knows Auto Sandman's state and
                                   # no change of it is on its way to the server; nothing until then.
                                   "(s => s && s.loaded && !s.pending ? (s.auto ? ',1' : ',0') : '')"
                                   "(window.DreamSandman && window.DreamSandman.state()) + '|' + "
                                   "JSON.stringify(window.DreamFrontiers ? window.DreamFrontiers.state() : null)",
                                   None, self._web_view_read, (self.address_info, self.native_view))

    def _web_view_read(self, view, result, _data):
        self.reading_web_view = False
        try:
            name, _, tail = view.run_javascript_finish(result).get_js_value().to_string().partition('|')
            understand, _, frontiers = tail.partition('|')
            understand, _, sandman = understand.partition(',')
        except GLib.Error:
            # A page replaced during a reconnect has no selection to synchronize.
            return
        if _data[0] == self.address_info and self._trusted_studio_document():
            self._show_understand_state(understand == '1')
            if sandman in ('0', '1'):
                self._show_sandman_state(sandman == '1')
            if frontiers:
                try:
                    self._show_frontier_state(json.loads(frontiers))
                except (ValueError, TypeError):
                    pass
        if (_data == (self.address_info, self.native_view)
                and self._trusted_studio_document() and name in WEB_VIEWS):
            self.native_view = name
            if self.workspace.get_visible_child_name() == 'studio':
                self._highlight_navigation(name)

    def _studio_loaded(self, _view, event):
        if event == WebKit2.LoadEvent.FINISHED:
            self._dispatch_view()

    def _welcome(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_vexpand(True)
        self.onboarding = Onboarding(self)
        box.pack_start(self.onboarding, True, True, 0)
        self.welcome_title = label('', 'headline')
        self.welcome_description = label('', 'description')
        self.welcome_description.set_line_wrap(True)
        for text in (self.welcome_title, self.welcome_description):
            text.set_no_show_all(True)
            text.connect('notify::label', lambda widget, *_: widget.set_visible(bool(widget.get_text())))
        box.pack_start(self.welcome_title, False, False, 0)
        box.pack_start(self.welcome_description, False, False, 0)
        self.retry_studio = Gtk.Button(label='Reconnect conversation')
        self.retry_studio.connect('clicked', lambda _: self._connect_studio(force=True))
        self.retry_studio.set_sensitive(False)
        self.retry_studio.set_no_show_all(True)
        self.retry_studio.set_halign(Gtk.Align.CENTER)
        box.pack_start(self.retry_studio, False, False, 0)
        self.startup_retry = Gtk.Button(label='Retry Home')
        self.startup_retry.set_no_show_all(True)
        self.startup_retry.set_halign(Gtk.Align.CENTER)
        self.startup_retry.connect('clicked', lambda _: self._open_startup_view(self.startup_view))
        box.pack_start(self.startup_retry, False, False, 0)
        return box

    def child_env(self):
        env = dict(os.environ)
        # browser.sandbox_environment() set these for this process's own web views (DREAM-187); a session
        # and whatever it starts are not WebKit and do not inherit them.
        env.pop('WEBKIT_FORCE_SANDBOX', None)
        env.pop('GST_REGISTRY', None)
        env.update(DREAM_GUI='1', DREAM_DESKTOP_SESSION_FILE=str(self.discovery),
                   TERM='xterm-256color', COLORTERM='truecolor', PYTHONUNBUFFERED='1')
        env['PYTHONPATH'] = os.pathsep.join(filter(None, [str(HERE.parents[1]), env.get('PYTHONPATH')]))
        return env

    def open_terminal(self):
        self.workspace.set_visible_child_name('terminal')
        if not self.running:
            self.launch_request = None
            self.cli_args = []
            self.start_terminal()
        self.terminal.grab_focus()

    def new_session(self):
        if self.running:
            self.status('Finish this session with /quit in Chat or Terminal, then start another.')
            return
        self.launch_request = None
        self.cli_args = []
        self.open_setup()

    def _reconnect_provider_clicked(self, _button=None):
        if self.stopped:
            return
        if not self.running:
            self.status('This Dream process has ended. Choose New session; saved conversation history is preserved.')
            return
        if not self.address_info or not self.session_id:
            self.status('Session controls are not connected yet. Type /reconnect in Terminal; use /reconnect fresh only to start fresh provider context.')
            return
        if self._provider_reconnect_pending is not None:
            self.status('Provider reconnect is pending. No second request was sent.')
            return
        binding = (self.address_info, self.session_id, self.child_pid)
        self._provider_reconnect_pending = binding
        self.provider_reconnect.set_sensitive(False)
        self.provider_reconnect.set_label('Reconnecting…')
        self.status('Requesting provider reconnect. Your prompt will not be replayed.')

        def work():
            # Only Python state is read off the GTK thread; all widget updates
            # return through idle_add. Bind both dispatch and result to the child.
            if (self.stopped or not self.running
                    or binding != (self.address_info, self.session_id, self.child_pid)):
                message = 'Session changed before reconnect; no request was sent.'
            else:
                try:
                    message = reconnect_provider(binding[0], binding[1])
                except RecoveryError as error:
                    message = str(error)
                except Exception:
                    message = 'Reconnect outcome unconfirmed. Check Terminal before retrying; no automatic retry was sent.'
            GLib.idle_add(self._provider_reconnect_result, binding, message)

        try:
            threading.Thread(target=work, daemon=True).start()
        except RuntimeError:
            self._provider_reconnect_result(binding, 'Reconnect could not start. Type /reconnect in Terminal.')

    def _provider_reconnect_result(self, binding, message):
        if self.stopped or self._provider_reconnect_pending != binding:
            return False
        self._provider_reconnect_pending = None
        self.provider_reconnect.set_sensitive(True)
        self.provider_reconnect.set_label('Reconnect provider')
        if self.running and binding == (self.address_info, self.session_id, self.child_pid):
            self.status(message)
        return False

    def launch_selection(self, request):
        if self.running or self.engine_loader is not None:
            self.status('A session or model operation is already running.')
            return False
        self.native_view = 'chat'
        self._highlight_navigation('chat')
        self.launch_request = Path(self.private.name) / 'startup-request.json'
        self.launch_request.write_text(json.dumps(request))
        self.launch_request.chmod(0o600)
        self.launch_status.unlink(missing_ok=True)
        self.onboarding.message.set_text('Starting your session…')
        self.onboarding.set_running(True)
        self.start_terminal()

    def status(self, text: str):
        if hasattr(self, 'status_label') and not self.stopped:
            self.status_label.set_text(text)
            self.status_label.set_tooltip_text(text)

    def start_terminal(self):
        if self.running or self.stopped:
            return False
        self.discovery.unlink(missing_ok=True)
        close_intent.clear(self.discovery)      # DREAM-687: no earlier session's close answer or ready marker
        self.address_info = None
        self.page_base = None
        self.connected = False
        self.studio_failed = False
        self.show_sequence = 0
        self.closing = False
        self.running = True
        self.restart.set_sensitive(False)
        self.session_label.set_text('Choose an engine')
        self.session_label.get_style_context().remove_class('connected')
        self.studio.load_uri('about:blank')
        self.studio_stack.set_visible_child_name('welcome')
        self.welcome_title.set_text('')
        self.welcome_description.set_text('Starting your conversation…' if self.launch_request else 'Choose your engine in the Terminal tab.')
        env = self.child_env()
        # DREAM-688: the folder as it is now, not as it was when this module was imported (a test's redirect)
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        # DREAM-693: the process and a counter too. Two launches in one second shared a name, and the second
        # recorder truncated the first one's file.
        self.crash_log = config.LOG_DIR / (f"session-crash-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-"
                                           f"{next(_CRASH_LOG_SERIAL)}.log")
        env[CRASH_LOG_ENV] = str(self.crash_log)
        command = ([self.python, '-m', 'dream.desktop.startup', 'run', str(self.launch_request), str(self.launch_status)]
                   if self.launch_request else [self.python, '-m', 'dream', *self.cli_args])
        if not self.launch_request:
            self.workspace.set_visible_child_name('terminal')
        try:
            self.terminal.spawn_async(Vte.PtyFlags.DEFAULT, self.cwd, command,
                                     [f'{k}={v}' for k, v in env.items()], GLib.SpawnFlags.DEFAULT,
                                     None, None, -1, None, self._spawned, None)
        except (GLib.Error, TypeError, OSError) as exc:
            self.running = False
            self.restart.set_sensitive(True)
            self.session_label.set_text('Launch failed')
            self.onboarding.set_running(False)
            self.onboarding.message.set_text(f'Dream could not start: {exc}. Try again.')
            self.status(f'Dream could not start: {exc}. Use the restart button to retry.')
        if not self.launch_request:
            self.terminal.grab_focus()
        return False

    def _spawned(self, _term, pid, error, _data):
        if error:
            self.running = False
            self.restart.set_sensitive(True)
            self.session_label.set_text('Launch failed')
            self.onboarding.set_running(False)
            self.onboarding.message.set_text(f'Dream could not start: {error.message}')
            self.status(f'Dream could not start: {error.message}')
        else:
            self.child_pid = pid
            self.status('Starting your conversation…' if self.launch_request else 'Choose your engine in the Terminal tab.')

    def _child_exited(self, _term, wait_status):
        self.running = False
        self.child_pid = None
        if self.onboarding.load_only and self.engine_loader is None:
            self.onboarding.set_load_only(False)      # no session left to load a model into
        self._show_engine_state()
        self.connected = False
        self.restart.set_sensitive(True)
        self.session_label.set_text('Session ended' if wait_status == 0 else 'Session stopped')
        self.session_label.get_style_context().remove_class('connected')
        self.onboarding.set_running(False)
        self._read_launch_status()
        self.studio_stack.set_visible_child_name('welcome')
        self.workspace.set_visible_child_name('studio')
        self.navigate('home')
        self.welcome_description.set_text('Your terminal history is preserved. Start another conversation when ready.')
        self.status('Session ended. Choose an agent to start again; Terminal history is preserved.')
        if os.WIFSIGNALED(wait_status):   # DREAM-086: say what stopped it, how to continue, and where its traceback is
            sig = os.WTERMSIG(wait_status)
            try:
                name = signal.Signals(sig).name
            except ValueError:
                name = f'signal {sig}'
            log = self.crash_log
            traced = log is not None and log.exists() and log.stat().st_size > 0
            if log is not None and log.exists() and not traced:
                log.unlink()
            text = ((f'The session crashed ({name}).' if sig in CRASH_SIGNALS else f'The session was stopped by {name}.')
                    + ' Start a new session and type /resume to continue from its saved turns.'
                    + (f' Crash traceback: {log}' if traced else ''))
            self.session_label.set_text('Session crashed' if sig in CRASH_SIGNALS else 'Session stopped')
            self.onboarding.message.set_text(text)
            self.welcome_description.set_text(text)
            self.status(text)
        _note(f'session process exited, wait status {wait_status}')
        if self.closing:
            self.destroy()

    def _read_launch_status(self):
        if not self.launch_request or not self.launch_status.exists():
            return
        try:
            data = json.loads(self.launch_status.read_text())
            message = data['message']
            if data['state'] == 'loading' and data.get('updated_at'):
                elapsed = max(0, int(time.time() - data['updated_at']))
                message += f'\nElapsed: {elapsed // 60}m {elapsed % 60}s. You can open Terminal while loading.'
            self.onboarding.message.set_text(message)
            if data['state'] == 'error':
                self.session_label.set_text('Could not start')
        except (OSError, ValueError, KeyError):
            pass  # Atomic status may not exist before the child starts.

    def _poll(self):
        if self.stopped:
            return False
        if self.connected:
            self._sync_web_view()
        elif self.settings_view is not None:
            self._sync_startup_view()
        if self.running and not self.connected:
            self._read_launch_status()
        if self.polling or not self.running:
            return True
        self.polling = True
        pid = self.child_pid
        def work():
            address = session_address(self.discovery, pid)
            try:
                state = session_status(*address) if address else None
                error = None
            except Exception as exc:
                state, error = None, type(exc).__name__
            GLib.idle_add(self._polled, pid, address, state, error)
        threading.Thread(target=work, daemon=True).start()
        return True

    def _polled(self, pid, address, state, error):
        self.polling = False
        if self.stopped or pid != self.child_pid or not self.running:
            return False
        if state is not None:
            changed = self.address_info != address
            self.address_info = address
            self.page_base = page_base(state)
            self.connected = True
            self.retry_studio.set_sensitive(True)
            self.retry_studio.show()
            meta = state.get('session', state)
            self.session_id = str(meta.get('session_id') or '')
            provider = str(meta.get('provider') or 'Dream')
            model = str(meta.get('model') or '')
            self.session_label.set_text(provider + ('  /  ' + model[:36] if model else ''))
            self.session_label.set_tooltip_text(provider + ' ' + model)
            self.session_label.get_style_context().add_class('connected')
            if meta.get('workspace'):
                self.workspace_path = str(meta['workspace'])
                self.workspace_name.set_label(Path(meta['workspace']).name or str(meta['workspace']))
                self.folder.set_text(Path(meta['workspace']).name)
                self.folder.set_tooltip_text(meta['workspace'])
            if changed or (self.studio_failed and time.monotonic() - self.last_connect > 4):
                self._connect_studio()
                self.workspace.set_visible_child_name('studio')
                self.onboarding.spinner.stop()
                self.status('Conversation ready. Terminal and Browser are available in the sidebar.')
            sequence = state.get('show_sequence', 0)
            if isinstance(sequence, int) and sequence > self.show_sequence:
                self.show_sequence = sequence
                if self.native_view == 'chat':
                    # The Chat view shows the artifact beside the conversation itself (DREAM-233); when the page
                    # chose the Artifacts tab instead (a narrow window), the 700 ms view poll follows it.
                    self.status('Dream opened an artifact beside the chat.')
                else:
                    self.navigate('studio')
                    self.status('Dream opened an artifact in the Artifacts tab.')
            self._login_poll(pid, address, state)
        elif (error or not address) and self.connected:
            self.connected = False
            self.session_label.set_text('Studio reconnecting')
            self.session_label.get_style_context().remove_class('connected')
            self.status('Studio disconnected. Retrying automatically; your terminal remains available.')
        return False

    # --- provider sign-in windows (DREAM-246). Nothing here touches the session terminal or its state. ---

    def _login_poll(self, pid, address, state):
        """Act once on a sign-in window the session asked for, and deliver the answers still owed to it."""
        binding = (pid, address)
        request = self.login_tracker.take(binding, state)
        if request:
            request_id, provider = request
            self.login.launch(provider, self.cwd, lambda status: self.login_tracker.report(
                binding, request_id, provider, status))
        due = self.login_tracker.due()
        if self.login_sending or not due or not address:
            return
        self.login_sending = True
        base, token = address

        def work():
            delivered = []
            for request_id, provider, status in due:
                try:
                    if login_ack(base, token, request_id, provider, status):
                        delivered.append((request_id, status))
                except Exception:
                    break   # the session did not answer; the next poll tries again
            GLib.idle_add(self._login_sent, binding, delivered)
        threading.Thread(target=work, daemon=True).start()

    def _login_sent(self, binding, delivered):
        self.login_sending = False
        for request_id, status in delivered:
            self.login_tracker.sent(binding, request_id, status)
        return False

    def _connect_studio(self, force=False):
        if not self.address_info:
            self.status('Studio connects after you select an engine and workspace.')
            return
        base, token = self.address_info
        self.last_connect = time.monotonic()
        self.studio_failed = False
        self.studio_stack.set_visible_child_name('web')
        # The token rides in the fragment (DREAM-187); this view has no address bar, and the
        # page keeps it there so _trusted_studio_document can recognise its own document.
        self.studio.load_uri(f'{base}/?companion=1#token={quote(token)}')

    def _studio_policy(self, _view, decision, kind):
        if kind in (WebKit2.PolicyDecisionType.NAVIGATION_ACTION, WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION):
            action = decision.get_navigation_action()
            uri = action.get_request().get_uri()
            parsed = urlsplit(uri)
            # about:blank/srcdoc are used by the existing sandboxed artifact iframe.
            if parsed.scheme == 'about':
                return False
            # "Open in browser" (DREAM-111): a page of this session's page server goes to the
            # owner's default browser on a click, and never loads in this view.
            page = getattr(self, 'page_base', None)
            if isinstance(page, str) and uri.startswith(page):
                decision.ignore()
                if action.is_user_gesture():
                    self._open_in_default_browser(uri, embedded_fallback=True)
                return True
            if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION and _artex_frame(uri):
                return False                    # DREAM-776: the ARTEX page's frame
            trusted = self.address_info and uri.startswith(self.address_info[0] + '/')
            if not trusted:
                decision.ignore()
                if action.is_user_gesture() and parsed.scheme in ('http', 'https'):
                    self.workspace.set_visible_child_name('browser')
                    self.browser.navigate(uri)
                return True
        return False

    def _open_in_default_browser(self, uri, *, embedded_fallback=False):
        name = unquote(urlsplit(uri).path.rsplit('/', 1)[-1]) or 'the page'
        try:
            opened = Gio.AppInfo.launch_default_for_uri(uri, None)
        except GLib.Error:
            opened = False
        if opened:
            self.status(f'Opened {name} in your default browser.')
            return True
        if embedded_fallback:
            self.workspace.set_visible_child_name('browser')
            self.browser.navigate(uri)
            self.status(f'The default browser did not open; {name} opened in the Browser tab instead.')
        else:
            self.status('The default browser could not open. Use the sign-in page link to retry after fixing your browser launcher.')
        return False

    def _startup_settings_policy(self, view, decision, kind):
        if kind not in (WebKit2.PolicyDecisionType.NAVIGATION_ACTION, WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION):
            return False
        action = decision.get_navigation_action()
        uri = action.get_request().get_uri()
        base = self.settings_address[0] if self.settings_address else None
        if base and (uri.startswith(base + '/') or uri == 'about:blank'):
            return False
        decision.ignore()
        if action.is_user_gesture() and self._bots_external_uri(uri):
            self._open_in_default_browser(uri)
        return True

    def _studio_popup(self, view, action):
        uri = action.get_request().get_uri()
        base = (self.settings_address[0] if view is self.settings_view and self.settings_address
                else self.address_info[0] if view is self.studio and self.address_info else None)
        trusted = base and (view.get_uri() or '').startswith(base + '/')
        if trusted and action.is_user_gesture() and uri == 'about:blank':
            # Preserve the click while the local OAuth-start request returns its URL.
            popup = WebKit2.WebView.new_with_related_view(view)
            self._account_popups.add(popup)
            def close(*_):
                if popup in self._account_popups:
                    self._account_popups.remove(popup)
                    popup.destroy()
                return False
            def policy(_popup, decision, kind):
                if kind not in (WebKit2.PolicyDecisionType.NAVIGATION_ACTION, WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION):
                    return False
                target = decision.get_navigation_action().get_request().get_uri()
                if target == 'about:blank':
                    return False
                decision.ignore()
                if popup in self._account_popups and self._bots_external_uri(target):
                    self._open_in_default_browser(target)
                GLib.idle_add(close)
                return True
            popup.connect('decide-policy', policy)
            popup.connect('close', close)
            GLib.timeout_add_seconds(45, close)
            return popup
        if trusted and uri.startswith(base + '/'):
            if view is self.studio and (urlsplit(uri).path == '/api/download' or urlsplit(uri).path.startswith('/api/media/assets/')):
                self.studio.download_uri(uri)
            else:
                self.status('This link belongs to Dream. Use its workspace controls to open it.')
        elif trusted and action.is_user_gesture() and self._bots_external_uri(uri):
            self._open_in_default_browser(uri)
        return None

    def _studio_failed(self, _view, _event, _uri, error):
        if error.matches(WebKit2.NetworkError.quark(), WebKit2.NetworkError.CANCELLED):
            return True
        self.studio_failed = True
        self.welcome_title.set_text('Let’s reconnect your workspace.')
        self.welcome_description.set_text('Studio could not load. The terminal is still available.\nUse Reconnect Studio to try again.')
        self.studio_stack.set_visible_child_name('welcome')
        self.status('Studio could not load. Reconnect to try again.')
        return True

    def _studio_terminated(self, _view, reason):
        self.studio_failed = True
        hung = reason == WebKit2.WebProcessTerminationReason.TERMINATED_BY_API
        self.welcome_title.set_text('Your terminal is still here.')
        self.welcome_description.set_text(
            f'Studio stopped responding for {STUDIO_HANG_S} seconds, so it was closed. Reconnect to restore it.' if hung
            else 'The Studio browser stopped. Reconnect to restore the preview.')
        self.studio_stack.set_visible_child_name('welcome')
        self.status('Studio stopped responding — use Reconnect Studio.' if hung
                    else 'Studio browser stopped — use Reconnect Studio.')

    def _studio_responsive(self, view, _param):
        if view.get_is_web_process_responsive():
            if self.studio_hang:
                GLib.source_remove(self.studio_hang)
                self.studio_hang = 0
        elif not self.studio_hang:
            self.studio_hang = GLib.timeout_add_seconds(STUDIO_HANG_S, self._studio_hung)

    def _studio_hung(self):
        # Ending the process shows the reconnect screen (_studio_terminated); the session runs in its own process.
        self.studio_hang = 0
        if not self.stopped and not self.studio.get_is_web_process_responsive():
            self.studio.terminate_web_process()
        return False

    # --- the Bots view (DREAM-300): the runner behind it, its page, and the needs-you dot. The runner's token
    # reaches this view's URL and the poll's header, never the status bar or the journal. ---

    def _start_bots_runner(self):
        """Show the machine's running Bots runner, or start one for this window: `dream bots host` with this
        window as its parent, so it leaves when the window does. Retry comes back here."""
        ours = self.bots_runner is not None and self.bots_runner.poll() is None
        if not ours and bots_runner_address(self.bots_discovery) is None:
            command = [self.python, '-m', 'dream', 'bots', 'host', '--parent', str(os.getpid())]
            try:
                # Its announcement (the address, token included) goes nowhere: the discovery file carries it.
                # stderr stays the journal. Its own session: a Ctrl-C in the terminal that started Dream is not its.
                self.bots_runner = register_window_helper('bots', subprocess.Popen(
                    command, cwd=str(HERE.parents[1]), env=self._bots_env(),
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, start_new_session=True))
            except OSError as exc:
                self._bots_waiting(f'Bots did not start: {exc}. Retry, or run `dream bots host` in a terminal.')
                return
            ours = True
        self.bots_started_by_us = ours
        self.bots_deadline = time.monotonic() + BOTS_START_S
        self.bots_message.set_text('Starting Bots…')
        self.bots_retry.set_sensitive(False)
        GLib.timeout_add(500, self._bots_discover)

    def _bots_env(self):
        """A session's environment without the two keys that would have the runner report to this window as its
        session: it has its own discovery file, and it is not a GUI session."""
        env = self.child_env()
        for key in ('DREAM_GUI', 'DREAM_DESKTOP_SESSION_FILE'):
            env.pop(key, None)
        return env

    def _bots_discover(self):
        """Every 500 ms until the discovery file names a live runner; then the page loads and the poll starts."""
        if self.stopped:
            return False
        found = bots_runner_address(self.bots_discovery)
        if found is None:
            # A runner of ours that left with a status says why in the journal. Status 0 is another runner's lock
            # (it announced that runner's address and left): that runner's file is the next thing to find.
            failed = self.bots_started_by_us and self.bots_runner is not None and self.bots_runner.poll()
            if failed or time.monotonic() > self.bots_deadline:
                self._bots_waiting('Bots did not start. Retry, or run `dream bots host` in a terminal.')
                return False
            return True
        base, token = found
        self.bots_address = found
        # The token rides in the fragment, as Studio's does (DREAM-187).
        self.bots_view.load_uri(f'{base}/?companion=1#token={quote(token)}')
        self.bots_stack.set_visible_child_name('web')
        if not self.bots_timer:
            self.bots_timer = GLib.timeout_add_seconds(BOTS_POLL_S, self._bots_poll)
        return False

    def _bots_poll(self):
        if self.stopped or self.bots_address is None:
            self.bots_timer = 0
            return False
        if self.bots_polling:
            return True
        self.bots_polling = True
        base, token = self.bots_address

        def work():
            try:
                # Loopback with the runner's token in the header, never through a user-configured proxy.
                request = Request(base + '/api/state?brief=1', headers={'x-dream-token': token})
                with build_opener(ProxyHandler({})).open(request, timeout=2) as response:
                    data = json.loads(response.read(65537))
            except Exception:
                data = None   # the runner has gone, or did not answer in time
            GLib.idle_add(self._bots_polled, data if isinstance(data, dict) else None)
        threading.Thread(target=work, daemon=True).start()
        return True

    def _bots_polled(self, data):
        self.bots_polling = False
        if self.stopped:
            return False
        if data is None:
            if self.bots_timer:
                GLib.source_remove(self.bots_timer)
                self.bots_timer = 0
            self.bots_address = None
            self.bots_dot.hide()
            self._bots_waiting('Bots stopped. Retry.')
            return False
        self._bots_notifications.update(data.get('notifications', []), focused=self.is_active())
        needs = data.get('needs')
        if isinstance(needs, int) and needs > 0:
            self.bots_dot.show()
        else:
            self.bots_dot.hide()
        return False

    def _bots_waiting(self, text):
        """The view's waiting screen: what happened, and Retry as the way back."""
        self.bots_message.set_text(text)
        self.bots_stack.set_visible_child_name('waiting')
        self.bots_retry.set_sensitive(True)

    def focus_browser(self):
        self.workspace.set_visible_child_name('browser')
        self.browser.address.grab_focus()
        self.browser.address.select_region(0, -1)

    def find_terminal(self):
        self.workspace.set_visible_child_name('terminal')
        self.searchbar.set_search_mode(True)
        self.search.grab_focus()

    def _terminal_search(self, entry):
        text = entry.get_text()
        try:
            # PCRE2_UTF | PCRE2_CASELESS | PCRE2_MULTILINE.
            regex = Vte.Regex.new_for_search(re.escape(text), -1, 0x40000408) if text else None
            self.terminal.search_set_regex(regex, 0)
            self.terminal.search_set_wrap_around(True)
            if text:
                self.terminal.search_find_previous()
        except GLib.Error as exc:
            self.status(f'Search could not run: {exc.message}')

    def toggle_fullscreen(self):
        self.fullscreen_on = not self.fullscreen_on
        self.fullscreen() if self.fullscreen_on else self.unfullscreen()

    def _terminal_keys(self, _widget, event):
        # A modified-key sequence contains no Enter byte: permission prompts
        # must never mistake a request for a new line for approval/submission.
        shift = bool(event.state & Gdk.ModifierType.SHIFT_MASK)
        other = event.state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK
                               | Gdk.ModifierType.SUPER_MASK | Gdk.ModifierType.META_MASK)
        if shift and not other and event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            if self.running:
                self.terminal.feed_child(b'\x1b[13;2u')
            return True
        return False

    def _keys(self, _widget, event):
        ctrl = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(event.state & Gdk.ModifierType.SHIFT_MASK)
        alt = bool(event.state & Gdk.ModifierType.MOD1_MASK)
        key = Gdk.keyval_name(event.keyval).lower()
        if key == 'f11':
            self.toggle_fullscreen()
        elif ctrl and shift and key == 'c' and self.terminal.has_focus():
            self.terminal.copy_clipboard_format(Vte.Format.TEXT)
        elif ctrl and shift and key == 'v' and self.terminal.has_focus():
            self.terminal.paste_clipboard()
        elif ctrl and shift and key == 'f':
            self.find_terminal()
        elif ctrl and key == 'l':
            self.focus_browser()
        elif ctrl and key in ('1', '2', '3'):
            if key == '1':
                self.workspace.set_visible_child_name('terminal')
                self.terminal.grab_focus()
            else:
                self.workspace.set_visible_child_name('studio' if key == '2' else 'browser')
                (self.studio if key == '2' else self.browser.view).grab_focus()
        elif ctrl and key in ('plus', 'equal', 'minus', '0'):
            self.zoom = 1.0 if key == '0' else min(1.8, max(0.65, self.zoom + (-0.1 if key == 'minus' else 0.1)))
            self.terminal.set_font_scale(self.zoom)
        elif ctrl and key == 'f' and self.workspace.get_visible_child_name() == 'browser' and not self.terminal.has_focus():
            self.browser.find_page()
        elif ctrl and key == 'r' and not self.terminal.has_focus():
            self.browser.reload() if self.workspace.get_visible_child_name() == 'browser' else self._connect_studio(force=True)
        elif alt and key in ('left', 'right') and self.workspace.get_visible_child_name() == 'browser':
            self.browser.view.go_back() if key == 'left' else self.browser.view.go_forward()
        else:
            return False
        return True

    def shortcuts(self, _button):
        dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.INFO,
                                   buttons=Gtk.ButtonsType.CLOSE, text='Make yourself at home.')
        dialog.format_secondary_text('Ctrl+1  Focus terminal\nCtrl+2  Focus Studio\nCtrl+3  Focus browser\n'
                                     'Ctrl+L  Enter a browser address\nCtrl+Shift+C / V  Copy / paste terminal\n'
                                     'Ctrl+Shift+F  Find in terminal\nCtrl+F  Find in browser\n'
                                     'Ctrl+Plus / Minus / 0  Terminal text size\nF11  Fullscreen\n'
                                     'Shift+Enter / Alt+Enter  New line in a Dream prompt\nEnter  Send prompt\n\n'
                                     'Ctrl+C still interrupts Dream. Ctrl+D or /quit finishes the session.')
        dialog.run()
        dialog.destroy()

    def _close(self, *_):
        if not self.running:
            return False
        dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
                                   buttons=Gtk.ButtonsType.NONE, text='Finish this Dream session?')
        dialog.format_secondary_text('Dream will finish its current turn and save the conversation before this window '
                                     'closes. Saving to long-term memory also writes a summary and the memories worth '
                                     'keeping; that model pass can take several minutes.')
        # DREAM-185: the owner can label the memory this session saves ("09.28.26 - rocket animation - day 2").
        box = dialog.get_content_area()
        prompt = Gtk.Label(label='Label this memory (optional)', xalign=0)
        prompt.get_style_context().add_class('muted')
        label_entry = Gtk.Entry(placeholder_text='e.g. 09.28.26 - rocket animation - day 2', max_length=120,
                                activates_default=True)
        box.pack_start(prompt, False, False, 0)
        box.pack_start(label_entry, False, False, 0)
        prompt.show()
        label_entry.show()
        dialog.add_buttons('Keep working', Gtk.ResponseType.CANCEL,
                           'Close without saving to memory', Gtk.ResponseType.REJECT,
                           'Save to memory and close', Gtk.ResponseType.ACCEPT)
        dialog.set_default_response(Gtk.ResponseType.ACCEPT)
        response = dialog.run()
        memory_label = ' '.join(label_entry.get_text().split())
        dialog.destroy()
        if response in (Gtk.ResponseType.ACCEPT, Gtk.ResponseType.REJECT):
            if not self.running:
                # DREAM-693: the session ended while the dialog was open. Nothing is left to ask; close.
                self.destroy()
                return True
            quit_line = (('/quit save ' + memory_label).strip() if response == Gtk.ResponseType.ACCEPT
                         else '/quit nosave')
            save = response == Gtk.ResponseType.ACCEPT
            launched = self.child_pid               # the session this answer is for
            self.closing = True
            if self.address_info:
                base, token = self.address_info
                def finish():
                    try:
                        request = Request(base + '/api/prompt', data=json.dumps({'prompt': quit_line}).encode(),
                                          headers={'x-dream-token': token, 'Content-Type': 'application/json'})
                        with build_opener(ProxyHandler({})).open(request, timeout=3) as result:
                            result.read()
                    except Exception:
                        GLib.idle_add(self._close_failed, save, memory_label, launched)
                threading.Thread(target=finish, daemon=True).start()
            elif close_intent.deliver(self.discovery, self.child_pid, save, memory_label):
                # DREAM-687: no Studio to ask, but the session is up and now has the answer: it finishes its
                # turn, then closes as chosen. (Ctrl-D did not carry the answer, and did nothing with text typed.)
                pass
            elif self.launch_request and self.child_pid:
                # Cancel only this window's bootstrap. Its finally block frees
                # only its own model child; attached servers are never stopped.
                try:
                    os.kill(self.child_pid, signal.SIGINT)
                except ProcessLookupError:
                    self.destroy()
            else:
                self.terminal.feed_child(b'\x04')
            self.status('Finishing the session… You can still use the terminal.')
        return True

    def _opt_out_of_desktop_ping(self):
        """DREAM-456: GNOME's "not responding" box has Force Quit as its default button, so a key typed into a
        window that stalled for five seconds killed it. Dream's window stops answering that question (X11 only)
        and watches itself instead (crash_log.watch_alive). Done by a short process of its own: Xlib ends the
        process that gets an X error."""
        try:
            xid = self.get_window().get_xid()
        except Exception:     # not X11 (Wayland, the test display): the desktop has no such question to opt out of
            return False
        try:
            helper = register_window_helper('x11', subprocess.Popen(
                [sys.executable, '-m', 'dream.desktop.x11_ping', str(xid)], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            GLib.timeout_add(250, self._reap_x11_helper, helper)
        except OSError:
            pass
        return False

    @staticmethod
    def _reap_x11_helper(helper):
        if helper.poll() is None:
            return True
        unregister_window_helper('x11', helper)
        return False

    def _close_failed(self, save=None, label='', launched=None):
        # DREAM-687: Studio did not take the request (stopped, or not answering); the session itself still can.
        # DREAM-693: only the session the answer was given for. A callback that comes late finds another one.
        if (save is not None and launched is not None and launched == self.child_pid
                and close_intent.deliver(self.discovery, launched, save, label)):
            return False
        if launched is not None and launched != self.child_pid:
            return False                             # that session is gone; nothing to report on this one
        self.closing = False
        self.status('Could not request shutdown. Use Ctrl+D or /quit in the terminal, then close the window.')
        self.workspace.set_visible_child_name('terminal')
        self.terminal.grab_focus()

    def _destroy(self, *_):
        self.stopped = True
        for popup in tuple(getattr(self, '_account_popups', ())):
            self._account_popups.discard(popup)
            popup.destroy()
        timers = getattr(self, 'frontier_terminal_timers', None)
        if isinstance(timers, dict):
            for timer in timers.values():
                GLib.source_remove(timer)
            timers.clear()
        if getattr(self, 'settings_timer', None):
            GLib.source_remove(self.settings_timer)
        settings_process = getattr(self, 'settings_process', None)
        if settings_process is not None and settings_process.poll() is None:
            settings_process.terminate()
        if getattr(self, 'login', None) is not None:
            self.login.shutdown()   # stops only the sign-in window's own process, and does not wait
        if getattr(self, 'timer', None):
            GLib.source_remove(self.timer)
        if getattr(self, 'engine_timer', None):
            GLib.source_remove(self.engine_timer)
        if getattr(self, 'studio_hang', 0):
            GLib.source_remove(self.studio_hang)
        if getattr(self, 'bots_timer', 0):
            GLib.source_remove(self.bots_timer)
        runner = getattr(self, 'bots_runner', None)
        if getattr(self, 'bots_started_by_us', False) and runner is not None and runner.poll() is None:
            # The runner this window started goes with it, not waited for: it stops its bots and leaves on its
            # own. A runner another window or a terminal started is left alone.
            runner.send_signal(signal.SIGTERM)
        loader = getattr(self, 'engine_loader', None)
        if loader is not None and loader.poll() is None:
            # A load still running when the window closes: interrupt it as Ctrl-C would. Its cleanup stops the
            # engine it started, so no model is left loaded with nobody to unload it.
            loader.send_signal(signal.SIGINT)
        self.private.cleanup()
        Gtk.main_quit()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--python', required=True)
    parser.add_argument('--cwd', required=True)
    parser.add_argument('cli_args', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not Gtk.init_check([])[0]:
        parser.exit(1, 'Dream Desktop cannot connect to the graphical display. Run it from your desktop terminal.\n')
    Gdk.set_program_class('Dream')   # dialogs too carry the WM_CLASS that dream/computer.py refuses to drive
    cli_args = args.cli_args[1:] if args.cli_args[:1] == ['--'] else args.cli_args
    crash_log_arm_window()   # the window's own exit leaves its stacks on stderr (the journal, from the desktop menu)
    crash_log_watch_alive()  # DREAM-454: whether it had frozen when it ended, and where it was stuck
    crash_log_exempt_oomd()  # DREAM-488: oomd must not SIGKILL the window on memory pressure (owner approved)
    crash_log_keep_out_of_realtime()  # DREAM-660: the kernel SIGKILLs a window whose real-time thread overruns
    if not cli_args and os.environ.get('DREAM_DESKTOP_SINGLE_SESSION') != '1':
        from .workspace_window import WorkspaceWindow
        WorkspaceWindow(args.python, args.cwd)
    else:
        DreamWindow(args.python, args.cwd, cli_args)
    Gtk.main()
    _note('window main loop ended')


if __name__ == '__main__':
    main()
