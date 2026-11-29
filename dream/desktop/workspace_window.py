"""One native window, independent conversations, and a detachable workspace host.

The selected binding is a presentation choice. Neither switching a row nor losing
its WebKit/VTE client changes the backend's lifetime or another conversation's cwd.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from urllib.parse import quote, urlsplit
import uuid

from .window import (DreamWindow, Gtk, Gdk, GLib, Pango, Vte, WebKit2,
                     WEB_VIEWS, HERE, color, page_base, session_status, webview, _artex_frame)
from . import engine_controls
from ..workspaces.client import Client
from ..workspaces.host import LEFT_RUNNING, LEFTOVER_ALIVE, LEFTOVER_STOPPABLE
from .protocol import LoginTracker, login_ack
from ..workspaces.registry import private_dir, read_private, write_private

LIVE = frozenset(('starting', 'ready', 'running', 'waiting', 'stopping'))
RECOVERABLE = frozenset(('interrupted', 'failed', 'stopped', 'exited', 'disconnected', 'error'))


def leftover_running(row):
    """DREAM-601 (owner decision): this conversation's process was left running by an earlier background service,
    and Stop ends it. The service says so in the row's reason; one that is older than this window uses other
    words, so Stop stays off for it, as before."""
    return row.get('state') not in LIVE and row.get('error') in LEFTOVER_STOPPABLE


@dataclass
class Conversation:
    row: dict
    studio: object = None
    terminal: object = None
    address: tuple | None = None
    attachment: dict | None = None
    bridge_pid: int | None = None
    bridge_starting: bool = False
    bridge_failed: bool = False
    view: str = 'chat'
    connected: bool = False
    failed: bool = False
    load_failed: bool = False         # DREAM-451: this view's last page load failed; its page is not shown
    loaded: bool = False              # DREAM-465: the page has finished loading; a switch shows it only when ready
    last_used: float = 0
    flushing: bool = False
    eviction_blocked: bool = False
    page_base: str | None = None
    login_tracker: object = field(default_factory=LoginTracker)
    login_sending: bool = False
    missed: int = 0                   # DREAM-505: consecutive status pings this conversation did not answer
    bridge_respawns: int = 0          # DREAM-505: automatic terminal-viewer restarts since it last stayed up
    bridge_started: float = 0

    @property
    def key(self):
        return self.row['id'], self.row['generation']


class WorkspaceWindow(DreamWindow):
    allows_parallel_conversations = True

    def __init__(self, python, cwd, cli_args=None, *, client=None, autostart=True, max_views=6):
        self.conversations = {}
        self.recovery_drafts = {}
        self.active_id = None
        self.creating = False
        self.creating_pending = False
        self._load_start = None           # (loader, request): Load model and start, between its load and its attach
        self._continue_target = None      # DREAM-432: the conversation the chooser is picking a new agent for
        self._bring_in = None             # DREAM-788: the brought-in conversation the chooser is picking an agent for
        self._deleted_ids = set()         # DREAM-435: a list response from before a delete must not bring it back
        self._host_polling = False
        self._rail_signature = None
        self._selection_lock = threading.Lock()
        self._selection_serial = 0
        self._selection_saving = 0        # DREAM-610: selections on their way to the service, not yet answered
        self._host_ready = False
        self._managed_autostart = autostart
        self.max_views = max(1, max_views)
        self._initial_selection = True
        self._collapsed_projects = set()
        self._action_pending = set()
        self._rail_preferences = {}
        self._rail_syncing = False
        self._rail_narrow = False
        self.client = client if client is not None else Client(python, cwd)
        self._collapsed_projects = self._load_collapsed()      # DREAM-789: remembered across restarts
        super().__init__(python, cwd, list(cli_args or []), autostart=False)
        # DREAM-432: on the "not running" message page, the way to carry the conversation on with any agent.
        self.continue_other = Gtk.Button(label='Continue with another agent…')
        self.continue_other.set_no_show_all(True)
        self.continue_other.set_halign(Gtk.Align.CENTER)
        self.continue_other.connect('clicked', lambda _button: self.continue_with_agent())
        self.welcome.pack_start(self.continue_other, False, False, 0)
        self._empty_studio = self.studio
        self._empty_terminal = self.terminal
        self._terminal_box = self.terminal.get_parent()
        self._terminal_scroll = next(w for w in self._terminal_box.get_children() if isinstance(w, Gtk.Scrollbar))
        css = Gtk.CssProvider()
        css.load_from_path(str(HERE / 'workspace-style.css'))
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css,
                                               Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        self._build_rail()
        self.restart.set_label('New conversation')
        self.restart.set_tooltip_text('Create an independent conversation in any repository')
        self.restart.set_sensitive(True)
        self.connect('size-allocate', self._workspace_resize)
        self.connect('key-press-event', self._workspace_keys)
        if autostart:
            self._async(self._read_recovery_archives, self._recovery_archives_loaded)
            self._async(self.client.ensure, self._host_started)
            GLib.idle_add(lambda: self._open_startup_view('home') and False)
            GLib.idle_add(self._start_bots_runner)

    def _async(self, operation, done):
        """Only immutable bindings and client calls cross the GTK thread boundary."""
        def work():
            try:
                value, error = operation(), None
            except Exception as exc:
                value, error = None, str(exc)
            def finish():
                if not self.stopped:
                    done(value, error)
                return False
            GLib.idle_add(finish)
        threading.Thread(target=work, daemon=True).start()

    def _host_started(self, _value, error):
        if error:
            self.rail_message.set_text('Workspace host unavailable. Retry to reconnect. ' + error)
            self.host_retry.show()
            return
        self._host_ready = True
        self.host_retry.hide()
        self._poll()

    def _build_rail(self):
        self.project_rail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.project_rail.get_style_context().add_class('workspace-rail')
        self.project_rail.set_size_request(260, -1)
        heading = Gtk.Label(label='Conversations', xalign=0)
        heading.get_style_context().add_class('workspace-heading')
        self.project_rail.pack_start(heading, False, False, 0)
        self.new_conversation = Gtk.Button(label='+ New conversation')
        self.new_conversation.connect('clicked', lambda *_: self.new_session())
        self.project_rail.pack_start(self.new_conversation, False, False, 0)
        # DREAM-788: a conversation held in Claude Code or Codex, carried on here
        self.bring_in = Gtk.Button(label='Bring in from Claude or Codex…')
        self.bring_in.set_tooltip_text('Continue in Dream a conversation you had in Claude Code or Codex. '
                                       'It is copied in; the original is not changed.')
        self.bring_in.connect('clicked', lambda *_: self.bring_in_conversation())
        self.project_rail.pack_start(self.bring_in, False, False, 0)
        self.project_search = Gtk.SearchEntry(placeholder_text='Search conversations')
        self.project_search.set_width_chars(20)
        self.project_search.set_tooltip_text('Search conversation titles, projects, providers and models')
        self.project_search.get_accessible().set_name('Find projects and conversations')
        self.project_search.connect('search-changed', lambda *_: self._render_rail(force=True))
        self.project_rail.pack_start(self.project_search, False, False, 0)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.rail_scroll = scroll
        self.project_rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        scroll.add(self.project_rows)
        self.project_rail.pack_start(scroll, True, True, 0)
        self.rail_message = Gtk.Label(label='No conversations yet. Choose New conversation to begin.', xalign=0)
        self.rail_message.set_line_wrap(True)
        self.rail_message.set_max_width_chars(30)
        self.rail_message.get_style_context().add_class('muted')
        self.project_rail.pack_start(self.rail_message, False, False, 0)
        self.host_retry = Gtk.Button(label='Reconnect workspace host')
        self.host_retry.set_no_show_all(True)
        self.host_retry.connect('clicked', lambda *_: self._async(self.client.ensure, self._host_started))
        self.project_rail.pack_start(self.host_retry, False, False, 0)
        actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        actions.get_style_context().add_class('workspace-actions')
        action_heading = Gtk.Label(label='Selected conversation', xalign=0)
        action_heading.get_style_context().add_class('workspace-activity')
        self.selected_conversation_title = Gtk.Label(xalign=0)
        self.selected_conversation_title.set_ellipsize(Pango.EllipsizeMode.END)
        self.selected_conversation_title.set_max_width_chars(28)
        actions.pack_start(action_heading, False, False, 0)
        actions.pack_start(self.selected_conversation_title, False, False, 0)
        controls = Gtk.Box(spacing=6)
        self.stop_selected = Gtk.Button(label='Stop')
        self.recover_selected = Gtk.Button(label='Recover')
        self.stop_selected.set_tooltip_text('Stop only the selected conversation')
        self.recover_selected.set_tooltip_text('Explicitly recover this conversation; no prompt is replayed')
        self.stop_selected.connect('clicked', lambda *_: self.session_action('stop'))
        self.recover_selected.connect('clicked', lambda *_: self.session_action('recover'))
        controls.pack_start(self.stop_selected, True, True, 0)
        controls.pack_start(self.recover_selected, True, True, 0)
        actions.pack_start(controls, False, False, 0)
        manage = Gtk.Box(spacing=6)          # DREAM-435
        self.rename_selected = Gtk.Button(label='Rename…')
        self.delete_selected = Gtk.Button(label='Delete…')
        self.rename_selected.set_tooltip_text('Give the selected conversation a name')
        self.delete_selected.set_tooltip_text('Remove the selected conversation from this list (stop it first); '
                                              'its saved messages stay in Dream’s history')
        self.rename_selected.connect('clicked', lambda *_: self.rename_conversation())
        self.delete_selected.connect('clicked', lambda *_: self.delete_conversation())
        manage.pack_start(self.rename_selected, True, True, 0)
        manage.pack_start(self.delete_selected, True, True, 0)
        actions.pack_start(manage, False, False, 0)
        self.project_rail.pack_start(actions, False, False, 0)
        self.recovery_draft_buttons = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        recovery_scroll = Gtk.ScrolledWindow()
        recovery_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        recovery_scroll.set_propagate_natural_height(True)
        recovery_scroll.set_max_content_height(160)
        recovery_scroll.add(self.recovery_draft_buttons)
        self.project_rail.pack_start(recovery_scroll, False, False, 0)
        body = self.get_child().get_children()[0]
        body.pack_start(self.project_rail, False, False, 0)
        body.reorder_child(self.project_rail, 1)
        self.rail_toggle = Gtk.ToggleButton(label='Conversations')
        self.rail_toggle.set_tooltip_text('Show projects and conversations (Ctrl+Shift+P)')
        self.rail_toggle.connect('toggled', self._rail_toggled)
        self.get_titlebar().pack_start(self.rail_toggle)
        self.project_rail.show_all()
        self.project_rail.set_no_show_all(True)
        self.rail_toggle.show()
        self._sync_rail_visibility()
        self._update_controls()

    def _rail_context(self, view):
        return 'conversations' if view in ('chat', 'nested') else view

    def _rail_toggled(self, toggle):
        if not self._rail_syncing:
            self._rail_preferences[self._rail_context(self.native_view)] = toggle.get_active()
        self.project_rail.set_visible(toggle.get_active())

    def _sync_rail_visibility(self, view=None):
        view = view or self.native_view
        visible = self._rail_preferences.get(self._rail_context(view),
                                            view in ('chat', 'nested') and not self._rail_narrow)
        self._rail_syncing = True
        try:
            self.rail_toggle.set_active(visible)
            self.project_rail.set_visible(visible)
        finally:
            self._rail_syncing = False

    def _highlight_navigation(self, view):
        super()._highlight_navigation(view)
        if hasattr(self, 'rail_toggle'):
            self._sync_rail_visibility(view)

    def _workspace_resize(self, _widget, allocation):
        narrow = allocation.width < 1100
        if narrow != self._rail_narrow:
            self._rail_narrow = narrow
            self._sync_rail_visibility()

    def _workspace_keys(self, _widget, event):
        if (event.state & Gdk.ModifierType.CONTROL_MASK and event.state & Gdk.ModifierType.SHIFT_MASK
                and Gdk.keyval_name(event.keyval).lower() == 'p'):
            self.rail_toggle.set_active(not self.rail_toggle.get_active())
            if self.rail_toggle.get_active():
                self.project_search.grab_focus()
            return True
        return False

    def _load_collapsed(self):
        """DREAM-789: the repositories the owner left collapsed, from this machine's private workspace state. A missing
        or unreadable record is simply nothing collapsed."""
        try:
            data = json.loads(read_private(Path(self.client.root) / 'rail.json', limit=1024 * 1024))
            items = data.get('collapsed') if isinstance(data, dict) else None
            return {item for item in items if isinstance(item, str)} if isinstance(items, list) else set()
        except (OSError, ValueError, AttributeError, TypeError):
            return set()

    def _save_collapsed(self):
        """Only repositories that still have a conversation are kept, so the record cannot grow without end."""
        try:
            known = {slot.row.get('workspace') for slot in self.conversations.values()}
            self._collapsed_projects.intersection_update(known)
            write_private(Path(self.client.root) / 'rail.json',
                          json.dumps({'collapsed': sorted(self._collapsed_projects)}).encode())
        except (OSError, ValueError, AttributeError, TypeError):
            pass                        # remembering it is a convenience: the list itself is unaffected

    @staticmethod
    def _group_mark(slots):
        """What a collapsed repository still has to say: ('attention', words) when a conversation in it needs the
        owner, ('working', words) when one is at work, None when all are at rest."""
        working = False
        for slot in slots:
            state = slot.row.get('state', 'disconnected')
            if (state in ('waiting', 'interrupted', 'failed', 'error')
                    or ((slot.failed or slot.bridge_failed) and state in LIVE)
                    or (state not in LIVE and slot.row.get('error') in LEFTOVER_ALIVE)):
                return 'attention', 'Needs you'
            working = working or state in ('running', 'starting')
        return ('working', '● Working') if working else None

    def _render_rail(self, *, force=False):
        if not hasattr(self, 'project_rows'):
            return
        query = self.project_search.get_text().casefold().strip()
        signature = (self.active_id, query, tuple((c.key, c.row.get('title'), c.row.get('state'), c.row.get('model'),
                       c.row.get('error'), c.failed, c.bridge_failed, c.connected)
                      for c in self.conversations.values()))
        if not force and signature == self._rail_signature:
            self._update_controls()
            return
        self._rail_signature = signature
        focus = self.get_focus()
        focused_id = getattr(focus, '_conversation_id', None)
        # DREAM-769: the rebuild keeps the owner's place in the list (giving the focus back to a new row scrolled it
        # to the top).
        place = self.rail_scroll.get_vadjustment() if getattr(self, 'rail_scroll', None) is not None else None
        kept = place.get_value() if place is not None else None
        for child in self.project_rows.get_children():
            child.destroy()
        groups = {}
        for slot in self.conversations.values():
            row = slot.row
            if query and query not in ' '.join(str(row.get(k, '')) for k in ('title', 'workspace', 'provider', 'model')).casefold():
                continue
            groups.setdefault(row['workspace'], []).append(slot)
        self.row_buttons = {}
        for path, slots in sorted(groups.items(), key=lambda pair: pair[0].casefold()):
            # DREAM-789: the repository's row is a control and says so: its name, how many conversations it holds,
            # and, while it is collapsed, whether one of them is working or needs the owner.
            expander = Gtk.Expander()
            header = Gtk.Box(spacing=8)
            name = Gtk.Label(label=Path(path).name or path, xalign=0)
            name.set_ellipsize(Pango.EllipsizeMode.END)
            name.set_max_width_chars(20)
            name.get_style_context().add_class('workspace-project')
            header.pack_start(name, True, True, 0)
            said = WorkspaceWindow._group_mark(slots)
            mark = None
            if said is not None:
                mark = Gtk.Label(label=said[1])
                mark.get_style_context().add_class('workspace-state')
                mark.get_style_context().add_class(said[0])
                mark.set_no_show_all(True)
                header.pack_start(mark, False, False, 0)
            count = Gtk.Label(label=str(len(slots)))
            count.get_style_context().add_class('workspace-count')
            header.pack_start(count, False, False, 0)
            expander.set_label_widget(header)
            expander.set_label_fill(True)
            several = 'conversation' if len(slots) == 1 else 'conversations'
            expander.set_tooltip_text(f'{path}\n{len(slots)} {several}. Click to collapse or expand.')
            expander.get_accessible().set_name(f'{Path(path).name or path}, {len(slots)} {several}')
            expander.set_expanded(path not in self._collapsed_projects or bool(query))
            if mark is not None:
                mark.set_visible(not expander.get_expanded())
            def expanded(widget, _pspec, project=path, mark=mark):
                if widget.get_expanded():
                    self._collapsed_projects.discard(project)
                else:
                    self._collapsed_projects.add(project)
                if mark is not None:
                    mark.set_visible(not widget.get_expanded())
                remember = getattr(self, '_save_collapsed', None)
                if remember is not None and not query:       # a search opens every group; that is not a choice
                    remember()
            expander.connect('notify::expanded', expanded)
            group = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            group.set_margin_start(8)
            for slot in sorted(slots, key=lambda c: str(c.row.get('updated_at', '')), reverse=True):
                row = slot.row
                item = Gtk.Button()
                item._conversation_id = row['id']
                item.get_style_context().add_class('workspace-conversation')
                if row['id'] == self.active_id:
                    item.get_style_context().add_class('selected')
                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
                title = Gtk.Label(label=row.get('title') or 'New conversation', xalign=0)
                title.set_ellipsize(Pango.EllipsizeMode.END)
                title.set_max_width_chars(25)
                title.get_style_context().add_class('workspace-title')
                state = row.get('state', 'disconnected')
                if (slot.failed or slot.bridge_failed) and state in LIVE:
                    state = 'Reconnect'      # DREAM-505: only a running conversation has a view to reconnect
                elif state in ('interrupted', 'failed', 'error'):
                    state = 'Needs attention'
                elif state not in LIVE and row.get('error') in LEFTOVER_ALIVE:
                    state = 'Still running'      # DREAM-601: an earlier service's process; not "Recoverable" yet
                model = row.get('model') or row.get('provider') or 'Starting'
                metadata = Gtk.Box(spacing=8)
                detail = Gtk.Label(label=model, xalign=0)
                detail.set_ellipsize(Pango.EllipsizeMode.END)
                detail.set_max_width_chars(20)
                detail.get_style_context().add_class('workspace-activity')
                # DREAM-507: in a turn = a breathing green dot; waiting on an approval = it needs the owner.
                # DREAM-714: a turn sitting out a provider's stated wait (a usage limit's reset) is not working.
                held = row.get('held') if state == 'running' and isinstance(row.get('held'), dict) else None
                if held:
                    word = f"Waiting for {held.get('label') or 'the provider'} · until {held.get('until_text') or '?'}"
                    state = 'held'
                else:
                    word = {'running': '● Working', 'waiting': 'Waiting for you'}.get(state, state.capitalize())
                activity = Gtk.Label(label=word, xalign=1)
                activity.get_style_context().add_class('workspace-state')
                if state in ('running', 'starting'):
                    activity.get_style_context().add_class('working')
                    if state == 'running':
                        activity.get_style_context().add_class('in-turn')
                elif state in ('Reconnect', 'Needs attention', 'Still running', 'waiting', 'held'):
                    activity.get_style_context().add_class('attention')
                elif state == 'ready':
                    activity.get_style_context().add_class('ready')     # DREAM-806: yellow, not the grey of Stopped
                metadata.pack_start(detail, True, True, 0)
                metadata.pack_end(activity, False, False, 0)
                box.pack_start(title, False, False, 0)
                box.pack_start(metadata, False, False, 0)
                item.add(box)
                item.set_tooltip_text(f"{row.get('title', '')}\n{path}\n{model} · {state}")
                item.get_accessible().set_name(f"{row.get('title') or 'Conversation'}, {Path(path).name}, {model}, {state}")
                item.connect('clicked', lambda _w, ident=row['id']: self.select_conversation(ident))
                group.pack_start(item, False, False, 0)
                self.row_buttons[row['id']] = item
            expander.add(group)
            self.project_rows.pack_start(expander, False, False, 0)
        self.project_rows.show_all()
        if focused_id in self.row_buttons:
            self.row_buttons[focused_id].grab_focus()
        if place is not None:
            def back():
                place.set_value(kept)
                return False
            back()
            GLib.idle_add(back)          # again once the new rows have their places
        self.rail_message.set_text('No matching conversations.' if query and not groups else
                                  'No conversations yet. Choose New conversation to begin.' if not self.conversations else '')
        self._update_controls()

    def _update_controls(self):
        slot = self.conversations.get(self.active_id)
        selected_title = (slot.row.get('title') or 'New conversation') if slot else 'None selected'
        self.selected_conversation_title.set_text(selected_title)
        self.selected_conversation_title.set_tooltip_text(selected_title)
        pending = slot and slot.key in self._action_pending
        self.stop_selected.set_sensitive(bool(slot and (slot.row.get('state') in LIVE or leftover_running(slot.row))
                                              and not pending))
        self.recover_selected.set_sensitive(bool(slot and (slot.row.get('state') not in LIVE or slot.failed or slot.bridge_failed or not slot.connected) and not pending))
        self.rename_selected.set_sensitive(bool(slot and not pending))
        self.delete_selected.set_sensitive(bool(slot and slot.row.get('state') not in LIVE and not pending))
        if slot and slot.row.get('error'):
            self.rail_message.set_text(str(slot.row['error']))

    def _accept_rows(self, payload):
        for row in payload.get('sessions', []):
            ident = row['id']
            if ident in self._deleted_ids:
                continue
            old = self.conversations.get(ident)
            if old:
                # Host requests execute off-thread: an older list response can
                # arrive after explicit recovery has installed a newer owner.
                # Never destroy newer widgets or resurrect an earlier process.
                if row['generation'] < old.row['generation']:
                    continue
                if (row['generation'] == old.row['generation']
                        and row.get('updated_at', 0) < old.row.get('updated_at', 0)):
                    continue
            if old and old.key == (ident, row['generation']):
                old.row = dict(row)
                if row.get('state') not in LIVE:
                    self._set_connection(old, False)
                if ident == self.active_id:
                    self.running = row.get('state') in LIVE
            else:
                if old:
                    self._preserve_replaced_slot(old)
                self.conversations[ident] = Conversation(dict(row), view=old.view if old else 'chat')
                if ident == self.active_id:
                    self.active_id = None
                    self.select_conversation(ident, persist=False)
        if self._initial_selection:
            self._initial_selection = False
            selected = payload.get('selection') or {}
            ident = selected.get('id') or selected.get('session_id')
            if ident in self.conversations:
                self.conversations[ident].view = selected.get('view', 'chat')
                self.select_conversation(ident, persist=False)
        self._render_rail()

    def _poll(self):
        if self.stopped:
            return False
        if self.settings_view is not None:
            self._sync_startup_view()
        if not getattr(self, '_host_ready', False) or self._host_polling:
            return True
        self._host_polling = True
        slot = self.conversations.get(self.active_id)
        binding = slot.key if slot else None
        # DREAM-610: which selection this poll's answer can be compared with (see _reconcile_selection).
        selection = None if self._selection_saving else self._selection_serial
        def work():
            rows = self.client.list()
            attachment, state, error = None, None, None
            if binding:
                try:
                    attachment = self.client.attach(*binding)
                    state = session_status(attachment['base'], attachment['token'])
                except Exception as exc:
                    error = str(exc)
            return rows, attachment, state, error
        def done(value, error):
            self._host_polling = False
            if error:
                self.rail_message.set_text('Workspace host disconnected. Cached conversations remain open. ' + error)
                self.host_retry.show()
                for cached in self.conversations.values():
                    self._set_connection(cached, False)
                self._update_controls()
                return
            self.host_retry.hide()
            rows, attachment, state, failure = value
            self._accept_rows(rows)
            self._reconcile_selection(rows, selection)
            current = self.conversations.get(self.active_id)
            if not current or current.key != binding:
                return
            if attachment and state is not None:
                self._attach_slot(current, attachment, state, binding=binding)
            elif failure and current.row.get('state') != 'starting':
                current.missed += 1
                if current.missed < 3 and current.row.get('state') in LIVE:
                    return      # DREAM-505: a busy conversation can miss a ping; three in a row is a disconnect
                self._set_connection(current, False)
                current.failed = True
                self._render_rail(force=True)
                self.rail_message.set_text('Disconnected. Cached conversation preserved; use Recover. ' + failure)
                self.recover_selected.set_sensitive(current.key not in self._action_pending)
                self._show_not_running(current)
            elif not attachment:
                self._show_not_running(current)
            if self.connected and not self.creating:
                self._sync_web_view()
        self._async(work, done)
        return True

    def _attach_slot(self, slot, attachment, state, *, binding=None):
        if (self.conversations.get(slot.row['id']) is not slot or slot.row['id'] != self.active_id
                or (binding is not None and slot.key != binding)):
            return False
        address = (attachment['base'], attachment['token'])
        changed = slot.address != address
        slot.address, slot.attachment, slot.connected = address, attachment, True
        slot.missed = 0
        if slot.failed and not slot.load_failed:
            slot.failed = False      # DREAM-505: it just answered; a past missed ping must not keep saying Reconnect
        self.address_info = address
        self._set_connection(slot, True)
        self.child_pid = attachment.get('backend_pid')
        self.session_id = attachment.get('session_id') or state.get('session', state).get('session_id', '')
        slot.page_base = self.page_base = page_base(state)
        if attachment.get('discovery'):
            self.discovery = Path(attachment['discovery'])
        self.running = slot.row.get('state') in LIVE
        self.session_label.set_text(f"{slot.row.get('provider', '')} / {slot.row.get('model', '')}")
        self._ensure_widgets(slot)
        if changed or not slot.studio.get_uri():
            slot.studio.load_uri(f'{address[0]}/?companion=1#token={quote(address[1])}')
        if not self.creating:
            if slot.loaded:
                self.studio_stack.set_visible_child_name('web')
                self._clear_notice()
            else:
                self._show_page_or_reason(slot)
        self._update_controls()
        self._login_poll(self.child_pid, address, state)

    def _login_poll(self, pid, address, state):
        slot = self.conversations.get(self.active_id)
        if not slot:
            return
        tracker = slot.login_tracker
        binding = (pid, address)
        request = tracker.take(binding, state)
        if request:
            request_id, provider = request
            self.login.launch(provider, slot.row['workspace'],
                              lambda status: tracker.report(binding, request_id, provider, status))
        due = tracker.due()
        if slot.login_sending or not due or not address:
            return
        slot.login_sending = True
        def send():
            delivered = []
            for request_id, provider, status in due:
                if login_ack(*address, request_id, provider, status):
                    delivered.append((request_id, status))
            return delivered
        def done(delivered, error):
            slot.login_sending = False
            for request_id, status in delivered or []:
                tracker.sent(binding, request_id, status)
        self._async(send, done)

    def _ensure_widgets(self, slot):
        if slot.studio is None:
            slot.studio = webview(local_only=True)
            slot.loaded = False
            for signal, callback in (('decide-policy', self._studio_policy), ('create', self._studio_popup),
                    ('load-failed', self._studio_failed), ('load-changed', self._studio_loaded),
                    ('web-process-terminated', self._studio_terminated),
                    ('notify::is-web-process-responsive', self._studio_responsive)):
                slot.studio.connect(signal, callback)
            self._register_startup_actions(slot.studio)
            self._register_folder_view(slot.studio)
            # DREAM-445: a file dragged onto this conversation is uploaded to it and shown as an attachment.
            from . import file_drop
            file_drop.watch(slot.studio, lambda _view, owner=slot: owner.address if owner.connected else None)
            slot.studio.get_context().connect('download-started',
                lambda context, download, owner=slot: self.browser._download(context, download)
                if owner.row['id'] == self.active_id else download.cancel())
        if slot.terminal is None:
            terminal = Vte.Terminal()
            terminal.set_font(Pango.FontDescription('DejaVu Sans Mono 11'))
            terminal.set_colors(color('#f2f2f2'), color('#000000'), [])
            terminal.set_scrollback_lines(20000)
            terminal.set_scroll_on_output(False)
            terminal.set_scroll_on_keystroke(True)
            terminal.connect('key-press-event', self._terminal_keys)
            terminal.connect('child-exited', self._child_exited)
            slot.terminal = terminal
        if slot.row['id'] == self.active_id:
            self._mount(slot)
        if (self._managed_autostart and slot.bridge_pid is None and not slot.bridge_starting
                and not slot.bridge_failed and slot.row.get('state') in LIVE):
            self._spawn_bridge(slot)

    def _mount(self, slot):
        existing = self.studio_stack.get_child_by_name('web')
        if existing is not slot.studio:
            if existing:
                self.studio_stack.remove(existing)
            self.studio_stack.add_named(slot.studio, 'web')
        if self.terminal is not slot.terminal:
            parent = self.terminal.get_parent()
            if parent:
                parent.remove(self.terminal)
            self._terminal_box.pack_start(slot.terminal, True, True, 8)
            self._terminal_box.reorder_child(slot.terminal, 0)
        self.studio, self.terminal = slot.studio, slot.terminal
        self._terminal_scroll.set_adjustment(self.terminal.get_vadjustment())
        self.studio.show()
        self.terminal.show()

    def _spawn_bridge(self, slot):
        if slot.bridge_starting:
            return
        slot.bridge_starting = True
        slot.bridge_failed = False
        key = slot.key
        command = [self.python, '-m', 'dream.workspaces.client', 'terminal', '--state-root', str(self.client.root),
                   '--id', key[0], '--generation', str(key[1]), '--python', self.python, '--cwd', self.cwd]
        env = self.child_env()
        for name in ('DREAM_DESKTOP_SESSION_FILE', 'DREAM_DESKTOP_STARTUP_STATUS', 'DREAM_DESKTOP_INPUT'):
            env.pop(name, None)
        def spawned(_terminal, pid, error, _data=None):
            slot.bridge_starting = False
            if error:
                slot.bridge_failed = True
                if slot.row['id'] == self.active_id:
                    self.status('Terminal viewer disconnected. Recover reconnects it without restarting your work.')
            else:
                slot.bridge_pid = pid
                slot.bridge_started = time.monotonic()
        try:
            slot.terminal.spawn_async(Vte.PtyFlags.DEFAULT, self.cwd, command,
                [f'{k}={v}' for k, v in env.items()], GLib.SpawnFlags.DEFAULT, None, None, -1, None, spawned, None)
        except (GLib.Error, TypeError, OSError) as exc:
            spawned(slot.terminal, None, exc)


    def _save_binding(self):
        slot = self.conversations.get(self.active_id)
        if slot:
            if self.native_view in ('chat', 'nested'):
                slot.view = self.native_view
            slot.last_used = time.monotonic()
            self._visibility(slot, False)
        if self.studio_hang:
            GLib.source_remove(self.studio_hang)
            self.studio_hang = 0
        pending = getattr(self, '_terminal_folder_pick', None)
        if pending:
            pending['dialog'].destroy()
            self._terminal_folder_pick = None
        self._terminal_folder_epoch += 1

    def select_conversation(self, ident, *, persist=True):
        slot = self.conversations.get(ident)
        if slot is None:
            return False
        self._save_binding()
        self.active_id = ident
        self.creating = False
        self.onboarding.serial += 1
        self.onboarding.hide()
        self.native_view = slot.view if slot.view in ('chat', 'nested') else 'chat'
        self.address_info = slot.address
        self.connected = slot.connected
        self.running = slot.row.get('state') in LIVE
        self.session_id = (slot.attachment or {}).get('session_id') or slot.row.get('session_id', '')
        self.child_pid = (slot.attachment or {}).get('backend_pid')
        self.page_base = slot.page_base
        self.studio_failed = slot.failed
        self.reading_web_view = False
        self.show_sequence = 0
        self._provider_reconnect_pending = None
        self.provider_reconnect.set_sensitive(True)
        self.provider_reconnect.set_label('Reconnect provider')
        self.workspace_path = slot.row['workspace']
        self.workspace_name.set_label(Path(self.workspace_path).name or self.workspace_path)
        self.folder.set_text(Path(self.workspace_path).name)
        self.folder.set_tooltip_text(self.workspace_path)
        self.session_label.set_text(f"{slot.row.get('provider', '')} / {slot.row.get('model', '')}")
        slot.last_used = time.monotonic()
        self._ensure_widgets(slot)
        if slot.address and not slot.studio.get_uri():
            self._connect_studio()
        self.workspace.set_visible_child_name('studio')
        self._clear_notice()
        self._show_page_or_reason(slot)      # DREAM-432/451: no page to show: say why, never a white page
        self._highlight_navigation(self.native_view)
        self._visibility(slot, True)
        self._dispatch_view()
        self._render_rail(force=True)
        if persist:
            self._persist_selection(slot)
        self._evict_idle_views()
        self._poll()
        return True

    def _show_page_or_reason(self, slot):
        """DREAM-451 (owner, 2026-11-14: [feedback]): the
        conversation's web view is shown only when it holds a page. Selecting a conversation that is not running
        showed the reason, but the left menu (Chat, Home, …) then switched to its never-loaded view: a blank white
        area until the next poll. A view whose page failed to load is not shown either."""
        if slot.studio is not None and slot.studio.get_uri() and not slot.load_failed and slot.loaded:
            self.studio_stack.set_visible_child_name('web')
        else:
            self._show_not_running(slot, force=True)

    def _show_not_running(self, slot, *, force=False):
        """DREAM-432: the selected conversation has no page to show (its process is starting, or ended): the message
        page says which and why -- the host's reason, such as the model that is not loaded -- instead of a blank white
        web view. A view already showing the conversation (its cached page after a disconnect) is left as it is."""
        if (self.creating or slot.row.get('id') != self.active_id
                or (not force and slot.studio is not None and slot.studio.get_uri())):
            return
        self.onboarding.hide()
        self.retry_studio.hide()
        self.startup_retry.hide()
        self.studio_stack.set_visible_child_name('welcome')
        if slot.load_failed and slot.row.get('state') in LIVE:
            self.continue_other.hide()
            self.welcome_title.set_text('This conversation’s page did not load')
            self.welcome_description.set_text('The conversation is still running. Press Recover in the Conversations '
                                              'list to reconnect to it. Nothing is sent again.')
        elif slot.row.get('state') in LIVE:
            self.continue_other.hide()
            self.welcome_title.set_text('Opening this conversation…')
            self.welcome_description.set_text(
                f"Starting it with {slot.row.get('model') or slot.row.get('provider') or 'its model'}.")
        else:
            self.welcome_title.set_text('This conversation is not running')
            reason = slot.row.get('error') or 'Its process has stopped.'
            self.welcome_description.set_text(
                f'{reason}\n\nPress Recover in the Conversations list to open it again, or continue it with another '
                'agent. Its messages are kept.')
            self.continue_other.show()

    def _clear_notice(self):
        self.welcome_title.set_text('')
        self.welcome_description.set_text('')
        self.continue_other.hide()

    def continue_with_agent(self, ident=None):
        """DREAM-432: pick the agent that carries a conversation on -- Claude Code, Codex, Grok, a local model -- when
        its own cannot (no local model running) or the owner wants another. The same conversation continues: its saved
        text comes back on the chosen agent and no prompt is replayed (Host.dispatch 'recover' with a choice)."""
        slot = self.conversations.get(ident or self.active_id)
        if not slot or slot.row.get('state') in LIVE or slot.key in self._action_pending:
            return False
        if not self.open_setup():
            return False
        self._continue_target = slot.row['id']
        self.onboarding.folder.set_filename(slot.row['workspace'])
        title = slot.row.get('title') or 'this conversation'
        text = f'Choose who continues “{title}”. Its messages are kept; nothing is replayed.'
        self.onboarding.message.set_text(text)
        self.status(text)
        return True

    def _continue_conversation(self, request):
        """The chooser's choice for `continue_with_agent`: the same conversation, recovered onto that agent."""
        ident = self._continue_target
        slot = self.conversations.get(ident)
        if slot is None or slot.row.get('state') in LIVE:
            self._continue_target = None
            self.onboarding.message.set_text('That conversation is open again already. Choose it in the list.')
            return
        self.creating_pending = True
        self.onboarding.set_running(True)
        self.onboarding.message.set_text('Continuing the conversation…')
        binding, earlier = slot.key, slot.row.get('model') or slot.row.get('provider')
        request_id = str(uuid.uuid4())
        def done(row, error):
            self.creating_pending = False
            self.onboarding.set_running(False)
            if error:
                self.onboarding.message.set_text(f'Could not continue it: {error}. Choose another agent, or Cancel.')
                return
            self._continue_target = None
            self.creating = False
            self._accept_rows({'sessions': [row]})
            self.select_conversation(row['id'])
            now = row.get('model') or row.get('provider')
            self.rail_message.set_text(f'Continuing on {now} (it was on {earlier}). No prompt was replayed.')
        self._async(lambda: self.client.recover(*binding, request_id=request_id, choice=request['choice'],
                                                effort=request.get('effort')), done)

    def _unload_clicked(self, button):
        # DREAM-489 (owner, 2026-11-18: [feedback]): the DREAM-433 pre-stop here paused conversations
        # by their registry provider, which goes stale the moment a chat is switched to a frontier model -- so unloading
        # the LOCAL model wrongly stopped frontier chats and left them demanding the now-unloaded local model to
        # reconnect. Back to the plain unload: free the GPU, stop only a local reply in flight, leave conversations be.
        return super()._unload_clicked(button)

    def rename_conversation(self, ident=None):
        """DREAM-435: name a conversation (each one was "New conversation")."""
        slot = self.conversations.get(ident or self.active_id)
        if not slot or slot.key in self._action_pending:
            return False
        dialog = Gtk.Dialog(title='Rename conversation', transient_for=self, modal=True)
        dialog.add_buttons('Cancel', Gtk.ResponseType.CANCEL, 'Rename', Gtk.ResponseType.ACCEPT)
        dialog.set_default_response(Gtk.ResponseType.ACCEPT)
        entry = Gtk.Entry(text=slot.row.get('title') or '', activates_default=True, max_length=120)
        entry.set_width_chars(36)
        area = dialog.get_content_area()
        area.set_border_width(12)
        area.set_spacing(8)
        area.pack_start(Gtk.Label(label='Name', xalign=0), False, False, 0)
        area.pack_start(entry, False, False, 0)
        dialog.show_all()
        response = dialog.run()
        title = ' '.join(entry.get_text().split())
        dialog.destroy()
        if response != Gtk.ResponseType.ACCEPT or not title or title == slot.row.get('title'):
            return False
        return self._rename(slot.row['id'], title)

    def _rename(self, ident, title):
        def done(row, error):
            if error:
                self.rail_message.set_text('Dream’s background service is older than this window. Close Dream with Stop all and close, then open it again.' if 'Unsupported workspace operation' in str(error)
                                           else f'Rename failed: {error}')
                return
            self._accept_rows({'sessions': [row]})
            self.status(f'Renamed to “{row.get("title")}”.')
        self._async(lambda: self.client.rename(ident, title), done)
        return True

    def delete_conversation(self, ident=None):
        """DREAM-435: remove a stopped conversation from the list after a confirmation. Its saved messages stay in
        Dream's history (the /resume picker in a chat for that project lists them); nothing on disk is erased."""
        slot = self.conversations.get(ident or self.active_id)
        if not slot or slot.key in self._action_pending or slot.row.get('state') in LIVE:
            return False
        title = slot.row.get('title') or 'New conversation'
        dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
                                   buttons=Gtk.ButtonsType.NONE, text=f'Delete “{title}”?')
        dialog.format_secondary_text('It is removed from the Conversations list. Its saved messages stay in Dream’s '
                                     'history: in a chat in the same project, type /resume to open them.')
        dialog.add_buttons('Cancel', Gtk.ResponseType.CANCEL, 'Delete', Gtk.ResponseType.ACCEPT)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        dialog.get_widget_for_response(Gtk.ResponseType.ACCEPT).get_style_context().add_class('destructive-action')
        response = dialog.run()
        dialog.destroy()
        if response != Gtk.ResponseType.ACCEPT:
            return False
        return self._delete(slot.key, title)

    def _delete(self, binding, title):
        self._action_pending.add(binding)
        self._update_controls()
        def done(_result, error):
            self._action_pending.discard(binding)
            if error:
                self.rail_message.set_text('Dream’s background service is older than this window. Close Dream with Stop all and close, then open it again.' if 'Unsupported workspace operation' in str(error)
                                           else f'Delete failed: {error}. Nothing was removed.')
                self._update_controls()
                return
            self._forget_slot(binding[0])
            self.status(f'Deleted “{title}” from the list.')
        self._async(lambda: self.client.delete(*binding), done)
        return True

    def _forget_slot(self, ident):
        self._deleted_ids.add(ident)
        slot = self.conversations.pop(ident, None)
        if slot is None:
            return
        self._dispose_slot(slot)
        if self.active_id == ident:
            self.active_id = None
            rest = sorted(self.conversations.values(), key=lambda c: str(c.row.get('updated_at', '')), reverse=True)
            if rest:
                self.select_conversation(rest[0].row['id'])
            else:
                self._open_startup_view('home')
        self._render_rail(force=True)

    def _persist_selection(self, slot):
        self._selection_serial += 1
        self._selection_saving += 1
        serial, ident, view = self._selection_serial, slot.row['id'], slot.view
        def save():
            with self._selection_lock:
                if serial == self._selection_serial:
                    return self.client.select(ident, view)
        def saved(_value, error):
            self._selection_saving -= 1
            if error:
                self.status('Selection was not saved; Dream will send it again. ' + error)
        self._async(save, saved)

    def _reconcile_selection(self, payload, serial):
        """DREAM-610: the service must know which conversation is on screen; it has that one's terminal fetched
        once a second otherwise (DREAM-601). A selection that failed on its way there left the visible terminal
        slow until the owner switched again. Now a poll that shows the service holding another selection sends
        this one again. `serial` is the selection the poll started from (None: one was on its way), so an answer
        from before a newer selection never re-sends an outdated one."""
        slot = self.conversations.get(self.active_id)
        if (slot is None or serial is None or serial != self._selection_serial or self._selection_saving
                or not any(row.get('id') == slot.row['id'] for row in payload.get('sessions', []))):
            return
        stored = payload.get('selection') or {}
        if (stored.get('id'), stored.get('view', 'chat')) != (slot.row['id'], slot.view):
            self._persist_selection(slot)

    def navigate(self, view):
        if self.creating:
            self.creating = False
            self.onboarding.serial += 1
            self.onboarding.hide()
        slot = self.conversations.get(self.active_id)
        if slot and view in WEB_VIEWS:
            self.native_view = view
            self.workspace.set_visible_child_name('studio')
            self._show_page_or_reason(slot)
            self._highlight_navigation(view)
            self._dispatch_view()
            if view in ('chat', 'nested'):
                slot.view = view
                self._persist_selection(slot)
            return True
        return super().navigate(view)

    def new_session(self):
        return self.open_setup(focus_workspace=True)      # every opening of the chooser starts clean (open_setup)

    # --- DREAM-788: bring a conversation in from Claude Code or Codex ------------------------------------------------
    def _bring_command(self, *arguments):
        """Dream's own importer, run with Dream's Python: its last line is its answer."""
        try:
            done = subprocess.run([self.python, '-m', 'dream.core.conversation_import', *arguments], cwd=self.cwd,
                                  env=self.child_env(), capture_output=True, text=True, timeout=900)
        except subprocess.TimeoutExpired:
            raise ValueError('Reading the conversations took too long.') from None
        except OSError:
            raise ValueError('Dream could not start its own importer.') from None
        # its answer is its last line; line feeds only (a conversation's name may hold other line-like characters)
        lines = [line for line in done.stdout.split('\n') if line.strip()]
        try:
            answer = json.loads(lines[-1])
        except (ValueError, IndexError):
            answer = None
        if not isinstance(answer, dict):
            print('dream conversation importer:', (done.stderr or done.stdout or '').strip()[-2000:], file=sys.stderr)
            raise ValueError('The importer stopped without an answer.')
        if answer.get('error'):
            raise ValueError(str(answer['error']))
        return answer

    @staticmethod
    def _bring_matches(conversations, query):
        """The listed conversations whose name, folder or tool contains every word typed."""
        words = query.casefold().split()
        return [row for row in conversations
                if all(word in ' '.join(str(row.get(key, '')) for key in ('title', 'folder', 'label')).casefold()
                       for word in words)]

    @staticmethod
    def _bring_detail(row):
        import datetime
        try:
            when = datetime.datetime.fromtimestamp(float(row.get('modified') or 0)).strftime('%b %-d, %H:%M')
        except (ValueError, OverflowError, OSError):
            when = ''
        parts = [row.get('label') or '', row.get('folder') or 'unknown folder', when]
        if not row.get('folder_exists'):
            parts.append('its folder is gone')
        elif row.get('imported'):
            parts.append('already in Dream')
        return ' · '.join(part for part in parts if part)

    def _bring_dialog(self):
        """The picker, built but not shown: (dialog, parts). `parts.fill(conversations)` lists them, `parts.chosen()`
        is the selected one."""
        dialog = Gtk.Dialog(title='Bring in a conversation', transient_for=self, modal=True)
        dialog.add_buttons('Cancel', Gtk.ResponseType.CANCEL, 'Bring in', Gtk.ResponseType.ACCEPT)
        dialog.set_default_response(Gtk.ResponseType.ACCEPT)
        dialog.set_default_size(560, 520)
        accept = dialog.get_widget_for_response(Gtk.ResponseType.ACCEPT)
        accept.set_sensitive(False)
        area = dialog.get_content_area()
        area.set_border_width(12)
        area.set_spacing(8)
        note = Gtk.Label(label='Looking for conversations in Claude Code and Codex…', xalign=0)
        note.set_line_wrap(True)
        search = Gtk.SearchEntry(placeholder_text='Search by name or folder')
        search.set_sensitive(False)
        rows = Gtk.ListBox()
        rows.set_selection_mode(Gtk.SelectionMode.SINGLE)
        rows.set_activate_on_single_click(False)
        rows.get_style_context().add_class('bring-list')
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(rows)
        area.pack_start(note, False, False, 0)
        area.pack_start(search, False, False, 0)
        area.pack_start(scroll, True, True, 0)
        state = {'all': []}

        def show():
            for child in rows.get_children():
                child.destroy()
            matching = WorkspaceWindow._bring_matches(state['all'], search.get_text())
            for found in matching:
                line = Gtk.ListBoxRow()
                line._found = found
                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                box.set_border_width(8)
                title = Gtk.Label(label=found.get('title') or 'Conversation', xalign=0)
                title.set_ellipsize(Pango.EllipsizeMode.END)
                title.get_style_context().add_class('workspace-project')
                detail = Gtk.Label(label=WorkspaceWindow._bring_detail(found), xalign=0)
                detail.set_ellipsize(Pango.EllipsizeMode.END)
                detail.get_style_context().add_class('workspace-activity')
                box.pack_start(title, False, False, 0)
                box.pack_start(detail, False, False, 0)
                line.add(box)
                if not found.get('folder_exists'):
                    line.set_sensitive(False)
                    line.set_selectable(False)
                    line.set_tooltip_text('The folder this conversation was held in is no longer there: '
                                          + str(found.get('workspace') or 'unknown'))
                else:
                    line.set_tooltip_text(str(found.get('workspace')))
                rows.add(line)
            rows.show_all()
            accept.set_sensitive(False)
            if state['all']:
                several = 'conversation' if len(state['all']) == 1 else 'conversations'
                note.set_text(f'{len(matching)} of {len(state["all"])} {several}. Choose one to carry on in Dream; '
                              'it is copied in and the original is not changed.')

        def fill(conversations, error=None):
            state['all'] = [row for row in (conversations or []) if isinstance(row, dict)]
            search.set_sensitive(bool(state['all']))
            if error:
                note.set_text(f'Could not read them: {error}')
            elif not state['all']:
                note.set_text('No Claude Code or Codex conversations were found on this computer.')
            show()
            if state['all']:
                search.grab_focus()

        def chosen():
            line = rows.get_selected_row()
            return getattr(line, '_found', None) if line is not None else None

        search.connect('search-changed', lambda *_: show())
        rows.connect('row-selected', lambda _box, line: accept.set_sensitive(line is not None))
        rows.connect('row-activated', lambda *_: dialog.response(Gtk.ResponseType.ACCEPT))
        from types import SimpleNamespace
        return dialog, SimpleNamespace(note=note, search=search, rows=rows, accept=accept, fill=fill, chosen=chosen)

    def bring_in_conversation(self):
        """DREAM-788: choose a conversation held in Claude Code or Codex and carry it on here."""
        if self.creating_pending:
            self.status('Conversation creation is pending. Existing conversations remain available.')
            return False
        dialog, parts = self._bring_dialog()
        open_ = {'yes': True}

        def listed(answer, error):
            if open_['yes']:
                parts.fill((answer or {}).get('conversations'), error)
        self._async(lambda: self._bring_command('list'), listed)
        dialog.show_all()
        response = dialog.run()
        found = parts.chosen()
        open_['yes'] = False
        dialog.destroy()
        if response != Gtk.ResponseType.ACCEPT or not found:
            return False
        return self._bring(found)

    def _bring(self, found):
        """Save the chosen conversation as a Dream conversation, then ask who continues it."""
        title, label = found.get('title') or 'that conversation', found.get('label') or 'the other tool'
        self.bring_in.set_sensitive(False)
        self.rail_message.set_text(f'Bringing in “{title}” from {label}…')

        def done(result, error):
            self.bring_in.set_sensitive(True)
            if error or not isinstance(result, dict):
                self.rail_message.set_text(f'Could not bring it in: {error or "no answer"}')
                return
            self._brought(result)
        self._async(lambda: self._bring_command('import', str(found.get('source')), str(found.get('path'))), done)
        return True

    def _brought(self, result):
        # a name the workspace service takes: printable characters only (a pasted colour code is not)
        title = ' '.join(''.join(ch if ch.isprintable() else ' ' for ch in str(result.get('title') or '')).split())[:120]
        title = title or 'Conversation'
        label = result.get('label') or 'another tool'
        if not self.open_setup():
            self.rail_message.set_text(f'“{title}” is in Dream now. Finish what is open, then choose Bring in again '
                                       'to carry it on.')
            return False
        # set only now, with the chooser open: every opening starts clean, so no other way of opening it carries this
        self._bring_in = {'session_id': result['session_id'], 'workspace': result['workspace'], 'title': title}
        self.onboarding.folder.set_filename(result['workspace'])
        folder = Path(result['workspace']).name or result['workspace']
        text = (f'Choose who continues “{title}” (from {label}). It stays in its own folder, {folder}. '
                'Its messages are kept; nothing is replayed.')
        self.onboarding.message.set_text(text)
        self.rail_message.set_text('')
        self.status(text)
        return True

    def open_setup(self, *, local_only=False, focus_workspace=False):
        if self.creating_pending:
            self.status('Conversation creation is pending. Existing conversations remain available.')
            return False
        if local_only and (self.engine_busy or self.engine_loader is not None):
            self.status('Wait for the current model operation to finish.')
            return False
        # DREAM-788: every opening of the chooser starts clean. A conversation being brought in or continued is set
        # by its own caller after this returns; left over from an earlier opening (the chooser was left by choosing
        # a conversation or a page), it would be created by whatever is chosen next.
        self._bring_in = None
        self._continue_target = None
        if local_only:
            self._save_binding()
            opened = super().open_setup(local_only=True, focus_workspace=focus_workspace)
            # DREAM-427: the chooser covers the selected conversation, so its 0.7 s poll must not put the
            # conversation back over it (_attach_slot shows the conversation unless setup is showing).
            self.creating = bool(opened)
            return opened
        self._save_binding()
        self.creating = True
        self.setup_return_view = self.native_view
        self.native_view = 'home'
        self.workspace.set_visible_child_name('studio')
        self.studio_stack.set_visible_child_name('welcome')
        self._clear_notice()
        self._highlight_navigation('home')
        self.onboarding.set_load_only(False)
        self.onboarding.set_running(False)
        self.onboarding.begin_selection()
        self.onboarding.folder.set_filename(self.workspace_path)
        self.onboarding.show()
        self.onboarding.load_catalog()
        (self.onboarding.folder if focus_workspace else self.onboarding.engines).grab_focus()
        return True

    def cancel_setup(self):
        if self.creating_pending:
            self.status('Creation is still pending. You can select another conversation while it finishes.')
            return False
        self.creating = False
        self._continue_target = None
        self._bring_in = None
        self.onboarding.serial += 1
        self.onboarding.spinner.stop()
        if self.active_id:
            return self.select_conversation(self.active_id, persist=False)
        return self._open_startup_view('home')

    def launch_selection(self, request):
        if self.creating_pending:
            return
        kind = request.get('choice', {}).get('kind')
        if kind == 'local':
            return self._load_and_start(request)
        if kind not in ('provider', 'attach'):
            self.onboarding.message.set_text('Choose an agent, a local model or the running local model.')
            return
        self._create_conversation(request)

    def _load_and_start(self, request):
        """Load model and start (DREAM-427). A conversation in the workspace host only attaches to a running engine:
        startup.run refuses to load there, so stopping one conversation never stops a model another one uses. This
        window loads the model as the sidebar's Load model does, outside every conversation, and the new conversation
        then attaches to it with the settings it was loaded with. The model stays loaded when that conversation
        stops; Unload model frees it."""
        if self.engine_loader is not None or self.engine_busy:
            self.onboarding.message.set_text('Wait for the current model operation to finish.')
            return False
        if self.engine_model:
            self.onboarding.message.set_text(
                f'{self.engine_model} is already loaded. Choose “{self.engine_model} · already running” to start a '
                'conversation on it, or use Unload model to load a different model.')
            return False
        self.creating_pending = True
        self.load_model(request)
        if self.engine_loader is None:          # the loader could not start; load_model said why
            self.creating_pending = False
            return False
        self._load_start = (self.engine_loader, request)
        self.onboarding.message.set_text('Loading the model, then starting the conversation. '
                                         'Large models can take several minutes.')
        return True

    def _load_finished(self, loader, returncode, error):
        start = self._load_start
        if start is None or start[0] is not loader or self.stopped or self.engine_loader is not loader:
            return super()._load_finished(loader, returncode, error)
        self._load_start = None
        result = super()._load_finished(loader, returncode, error)
        if returncode == 0:
            self._attach_after_load(start[1])
        else:
            self.creating_pending = False       # the base said why and made the chooser usable again
        return result

    def _attach_after_load(self, request):
        """Load model and start, second step: a new conversation attached to the model this window just loaded."""
        self.onboarding.set_running(True)
        self.onboarding.message.set_text('Model loaded. Starting the conversation…')
        folder = Path(self.private.name)
        def read():
            return engine_controls.served_model(), engine_controls.loaded_engine(folder)
        def done(value, error):
            served, loaded = value or (None, {})
            if error or not served:
                self.creating_pending = False
                self.onboarding.set_running(False)
                text = ('The model is loaded, but the engine did not report its name. Refresh, then choose the '
                        'running model to start a conversation.')
                self.onboarding.message.set_text(text)
                self.status(text)
                return
            attach = {key: request[key] for key in ('workspace', 'effort', 'context_self_edit',
                                                     'context_management', 'bots_context_self_edit') if key in request}
            attach['choice'] = dict(id='running', label=f'{served} · already running · vision unreported',
                                    provider='machx', model=served, ready=True, kind='attach', vision=None,
                                    display_name=served, load_method='Connect to running model',
                                    note='Uses the loaded model. Leaves it running on exit.')
            if loaded.get('model') == served and isinstance(loaded.get('options'), dict):
                # In the choice: a workspace host started before DREAM-427 passes choice fields through unchanged.
                attach['choice']['local_options'] = loaded['options']
            self._create_conversation(attach, hint=f' {served} stays loaded: Refresh, then choose '
                                                   f'“{served} · already running” to try again, or use Unload model.')
        self._async(read, done)

    def _close_model_loader(self):
        """A load-only Load model finished: show the selected conversation again. Load model and start keeps the
        chooser until its conversation exists."""
        if self.creating_pending:
            return
        closing = self.onboarding.load_only and self.engine_loader is None
        super()._close_model_loader()
        if closing and self.creating:
            self.creating = False
            if self.active_id in self.conversations:
                self.select_conversation(self.active_id, persist=False)

    def _create_conversation(self, request, *, hint=''):
        if self._continue_target:      # the chooser was opened to continue a conversation, not to start one
            return self._continue_conversation(request)
        brought = getattr(self, '_bring_in', None)
        if brought:
            # DREAM-788: a conversation brought in from Claude Code or Codex. It lives in the folder it was held in
            # (whatever the chooser's folder field says now) and starts from its saved messages.
            request = {**request, 'workspace': brought['workspace'], 'title': brought['title'],
                       'source_conversation_id': brought['session_id']}
        self.creating_pending = True
        self.onboarding.set_running(True)
        self.onboarding.message.set_text('Bringing the conversation over…' if brought
                                         else 'Creating an independent conversation…')
        request_id = str(uuid.uuid4())
        still_creating = self.creating
        def done(row, error):
            self.creating_pending = False
            self.onboarding.set_running(False)
            if error:
                self.onboarding.message.set_text('Could not create conversation: ' + error + hint)
                self.status('Conversation creation failed. Existing conversations were not changed.')
                return
            if brought and self._bring_in is brought:
                self._bring_in = None
            self._accept_rows({'sessions': [row]})
            if self.creating and still_creating:
                self.select_conversation(row['id'])
            else:
                self.status('New conversation created. Select it in Projects to open it.')
        self._async(lambda: self.client.create(request, request_id=request_id), done)

    def open_terminal(self):
        if self.active_id is None:
            return self.open_setup(focus_workspace=True)
        self.workspace.set_visible_child_name('terminal')
        self.terminal.grab_focus()

    def start_terminal(self):
        # Legacy controls must never spawn an unowned backend from this window.
        return self.open_terminal()

    def session_action(self, action, ident=None, *, model_checked=False):
        slot = self.conversations.get(ident or self.active_id)
        if not slot or slot.key in self._action_pending:
            return
        binding = slot.key
        earlier_model = slot.row.get('model')
        if (action == 'recover' and slot.row.get('state') not in LIVE and slot.row.get('provider') == 'machx'
                and not model_checked):
            # DREAM-432: a local conversation with no local model running continues with the agent the owner picks;
            # with one running it continues on it (the host does that), never "load one first".
            self._action_pending.add(binding)
            self._update_controls()
            def checked(served, _error):
                self._action_pending.discard(binding)
                self._update_controls()
                if served:
                    self.session_action('recover', slot.row['id'], model_checked=True)
                else:
                    self.continue_with_agent(slot.row['id'])
            self._async(engine_controls.served_model, checked)
            return
        if action == 'recover' and slot.row.get('state') in LIVE:
            # The backend is alive: reconnect the clients, never launch a duplicate.
            slot.failed = False
            if slot.studio:
                slot.studio.reload()
            if slot.bridge_pid is None and self._managed_autostart:
                self._spawn_bridge(slot)
            self._poll()
            self.status('Reconnecting this conversation’s views. No prompt was replayed.')
            return
        self._action_pending.add(binding)
        self._update_controls()
        def done(row, error):
            self._action_pending.discard(binding)
            if error:
                self.rail_message.set_text(f'{action.capitalize()} failed: {error}. Nothing was automatically retried.')
                self._update_controls()
                return
            self._accept_rows({'sessions': [row]})
            self._update_controls()
            if action == 'recover' and row.get('model') and earlier_model and row['model'] != earlier_model:
                self.rail_message.set_text(f"Continuing on {row['model']}, the model loaded now "
                                           f"(it was on {earlier_model}). No prompt was replayed.")
        if action == 'stop' and leftover_running(slot.row):
            # DREAM-601: the owner's Stop on a process an earlier service left running; the service proves it is
            # this conversation's own before it signals, and the row then says what happened.
            self._async(lambda: self.client.stop(*binding, leftover=True), done)
        elif action == 'stop':
            self._async(lambda: self.client.stop(*binding), done)
        elif action == 'recover':
            request_id = str(uuid.uuid4())
            self._async(lambda: self.client.recover(*binding, request_id=request_id), done)

    def _child_exited(self, terminal, _wait_status):
        for slot in self.conversations.values():
            if slot.terminal is terminal:
                slot.bridge_pid = None
                slot.bridge_failed = True
                if time.monotonic() - slot.bridge_started > 60:
                    slot.bridge_respawns = 0      # it had been up a while: this is a new interruption
                if (slot.row.get('state') in LIVE and self._managed_autostart and not self.stopped
                        and not getattr(self, 'closing', False) and slot.bridge_respawns < 3):
                    # DREAM-505: the viewer is only a window onto a conversation that is still running. Put it
                    # back, as Recover does for a live conversation, instead of leaving "Reconnect" to click.
                    slot.bridge_respawns += 1
                    GLib.timeout_add(1000 * slot.bridge_respawns, self._respawn_bridge, slot)
                elif slot.row['id'] == self.active_id and not self.stopped:
                    self.status('Terminal viewer disconnected. Your managed conversation is preserved; use Recover to reconnect.')
                    self.recover_selected.set_sensitive(True)
                self._render_rail()
                break

    def _respawn_bridge(self, slot):
        if (not self.stopped and not getattr(self, 'closing', False)
                and self.conversations.get(slot.row['id']) is slot and slot.row.get('state') in LIVE
                and slot.terminal is not None and slot.bridge_pid is None and not slot.bridge_starting):
            self._spawn_bridge(slot)
            self._render_rail()
        return False

    def _register_terminal_folder_picker(self):
        self._terminal_folder_pick = None
        self._terminal_folder_epoch = 0
        self._register_folder_view(self.studio)

    def _register_folder_view(self, view):
        manager = view.get_user_content_manager()
        manager.register_script_message_handler('dreamChooseTerminalFolder')
        manager.connect('script-message-received::dreamChooseTerminalFolder',
                        lambda _manager, result: self._choose_terminal_folder(view, result))
        view.connect('load-changed', lambda source, event: self._terminal_folder_navigation(source, event)
                     if source is self.studio else None)

    def _studio_policy(self, view, decision, kind):
        if view is self.studio:
            return super()._studio_policy(view, decision, kind)
        if kind in (WebKit2.PolicyDecisionType.NAVIGATION_ACTION, WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION):
            uri = decision.get_navigation_action().get_request().get_uri()
            slot = next((c for c in self.conversations.values() if c.studio is view), None)
            if (uri.startswith('about:') or (slot and slot.address and uri.startswith(slot.address[0] + '/'))
                    or (kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION and _artex_frame(uri))):   # DREAM-776
                return False
            decision.ignore()
            return True
        return False

    def _studio_popup(self, view, action):
        return super()._studio_popup(view, action) if view is self.studio or view is self.settings_view else None

    def _studio_loaded(self, view, event):
        slot = next((c for c in self.conversations.values() if c.studio is view), None)
        if event == WebKit2.LoadEvent.STARTED and slot:
            slot.load_failed = False
            slot.loaded = False
        if event == WebKit2.LoadEvent.FINISHED:
            if slot and slot.load_failed:
                return      # a failed load also finishes: the reason stays on screen, not a blank page
            if slot:
                slot.failed = False
                slot.loaded = True
                self._visibility(slot, slot.row['id'] == self.active_id and not self.creating)
                if (slot.row['id'] == self.active_id and not self.creating and slot.address
                        and self.workspace.get_visible_child_name() == 'studio'):
                    self.studio_stack.set_visible_child_name('web')
                    self._clear_notice()
            if view is self.studio and not self.creating:
                self._dispatch_view()

    def _studio_failed(self, view, _event, _uri, error):
        if error.matches(WebKit2.NetworkError.quark(), WebKit2.NetworkError.CANCELLED):
            return True
        self._view_failed(view, 'Conversation view disconnected. Use Recover; the backend is preserved.')
        return True

    def _studio_terminated(self, view, _reason):
        self._view_failed(view, 'Conversation view stopped. Use Recover; the backend is preserved.')

    def _view_failed(self, view, message):
        for slot in self.conversations.values():
            if slot.studio is view:
                slot.failed = True
                slot.load_failed = True
                if slot.row['id'] == self.active_id:
                    self.rail_message.set_text(message)
                    self.status(message)
                    self._update_controls()
                    self._show_not_running(slot, force=True)     # DREAM-451: the reason, not a blank white view
                break

    def _studio_responsive(self, view, param):
        if view is self.studio:
            return super()._studio_responsive(view, param)

    def _web_view_read(self, view, result, data):
        if view is self.studio:
            return super()._web_view_read(view, result, data)

    def _set_connection(self, slot, connected):
        slot.connected = bool(connected)
        if slot.row['id'] == self.active_id:
            self.connected = slot.connected
        if slot.studio:
            slot.studio.run_javascript('window.DreamWorkspaceVisibility && '
                'window.DreamWorkspaceVisibility.setConnected('
                + ('true' if slot.connected else 'false') + ');', None, None, None)

    def _visibility(self, slot, active):
        if slot.studio:
            slot.studio.run_javascript('window.DreamWorkspaceVisibility && window.DreamWorkspaceVisibility.setActive('
                                       + ('true' if active else 'false') + ');', None, None, None)
            self._set_connection(slot, slot.connected)

    def _evict_idle_views(self):
        live = [c for c in self.conversations.values() if c.studio is not None]
        candidates = sorted((c for c in live if c.row['id'] != self.active_id and not c.flushing and not c.eviction_blocked),
                            key=lambda c: c.last_used)
        for slot in candidates[:max(0, len(live) - self.max_views)]:
            self._flush_for_eviction(slot)

    def _flush_for_eviction(self, slot):
        slot.flushing = True
        view, binding, last_used = slot.studio, slot.key, slot.last_used
        # WebKit run_javascript does not await promises. Poll a per-attempt marker,
        # written only after the page's durable draft acknowledgement.
        marker = '__dreamEvict_' + uuid.uuid4().hex
        script = (f'window[{json.dumps(marker)}] = "pending";'
                  'Promise.resolve().then(() => window.DreamDraftPersistence ? '
                  'window.DreamDraftPersistence.flush() : false).then(ok => {'
                  f'window[{json.dumps(marker)}] = ok === true ? "saved" : "failed";'
                  '}, () => {' + f'window[{json.dumps(marker)}] = "failed";' + '});')
        view.run_javascript(script, None, None, None)
        def check(owner=slot, original=view, key=binding, name=marker, started=time.monotonic()):
            if self.stopped or owner.studio is not original or owner.key != key:
                owner.flushing = False
                return False
            def read(source, result, _data=None):
                try:
                    status = source.run_javascript_finish(result).get_js_value().to_string()
                except GLib.Error:
                    status = 'failed'
                if status == 'pending' and time.monotonic() - started < 5:
                    GLib.timeout_add(150, check)
                    return
                owner.flushing = False
                if (status == 'saved' and owner.row['id'] != self.active_id and owner.studio is original
                        and owner.last_used == last_used):
                    original.destroy()
                    owner.studio = None
                elif status != 'saved':
                    owner.eviction_blocked = True
                    self.status('Kept an inactive view because its draft could not be confirmed saved.')
            original.run_javascript(f'window[{json.dumps(name)}]', None, read, None)
            return False
        GLib.timeout_add(150, check)

    def _preserve_replaced_slot(self, slot):
        """Generation changes must not discard text from a failed draft PUT."""
        if slot.terminal is not None:
            parent = slot.terminal.get_parent()
            if parent:
                parent.remove(slot.terminal)
            slot.terminal.destroy()
            # Keep the current terminal alias valid until _mount replaces it.
        if slot.studio is None or not slot.studio.get_uri():
            # DREAM-451: nothing was ever loaded in this view (a Recover whose process ended at once), so there is no
            # draft in it. Each such attempt used to leave a "Previous draft" button that opened nothing.
            return
        self._visibility(slot, False)
        self._set_connection(slot, False)
        owner_row = dict(slot.row)
        owner_row['session_id'] = (slot.attachment or {}).get('session_id') or owner_row.get('session_id')
        entry = {'row': owner_row, 'slot': slot, 'capture': None, 'archive': None,
                 'error': 'Preserving the previous run’s draft…'}
        self.recovery_drafts[slot.key] = entry
        self._render_recovery_drafts()
        script = ('JSON.stringify(window.DreamDraftPersistence && '
                  'window.DreamDraftPersistence.captureRecovery ? '
                  'window.DreamDraftPersistence.captureRecovery() : null)')
        def captured(view, result, _data=None):
            try:
                raw = view.run_javascript_finish(result).get_js_value().to_string()
                if len(raw.encode('utf-8')) > 4 * 1024 * 1024:
                    raise ValueError('Recovery draft exceeds the private snapshot limit')
                capture = json.loads(raw)
                body = capture.get('body') if isinstance(capture, dict) else None
                empty = isinstance(body, dict) and not str(body.get('text') or '').strip() and not body.get('files')
                saved = (isinstance(capture, dict) and capture.get('dirty') is False
                         and not capture.get('incomplete'))
                if capture is None or empty or saved:
                    # Nothing unsaved in the replaced view: no text or files, or the page says its draft is already
                    # stored with the conversation. A capture that does not say either way is kept, as before.
                    self.recovery_drafts.pop(slot.key, None)
                    self._render_recovery_drafts()
                    return
                self._validate_recovery_capture(entry['row'], capture)
            except (GLib.Error, ValueError, TypeError, AttributeError) as exc:
                entry['error'] = 'Draft could not be archived. Its previous view is kept open: ' + str(exc)
                self._render_recovery_drafts()
                return
            entry['capture'] = capture
            def stored(path, error):
                if error:
                    entry['error'] = 'Private draft snapshot failed. The previous view is still kept open: ' + error
                else:
                    entry['archive'] = path
                    entry['error'] = 'Previous draft saved privately. Review or copy it before replacing a newer draft.'
                self._render_recovery_drafts()
            self._async(lambda: self._write_recovery_archive(entry['row'], capture), stored)
        slot.studio.run_javascript(script, None, captured, None)

    @staticmethod
    def _validate_recovery_capture(row, capture):
        if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                or type(row.get('generation')) is not int or row['generation'] < 1
                or not isinstance(row.get('workspace'), str)
                or not isinstance(row.get('session_id'), str)
                or not isinstance(capture, dict) or capture.get('conversation_id') != row['id']
                or capture.get('workspace') != row['workspace']
                or capture.get('session_id') != row.get('session_id')
                or type(capture.get('revision')) is not int or capture['revision'] < 0
                or not isinstance(capture.get('body'), dict)
                or not isinstance(capture['body'].get('text'), str)
                or not isinstance(capture['body'].get('files'), list)
                or len(capture['body']['files']) > 8):
            raise ValueError('Recovery snapshot identity or draft shape did not match its previous owner')

    def _write_recovery_archive(self, row, capture):
        self._validate_recovery_capture(row, capture)
        folder = private_dir(self.client.root / 'recovery-drafts')
        # A snapshot is append-only. It never overwrites a current server draft or
        # silently imports file capabilities from the old backend into the new one.
        identity = hashlib.sha256(json.dumps([row['id'], row['generation']]).encode()).hexdigest()[:24]
        path = folder / (identity + '-' + uuid.uuid4().hex + '.json')
        data = json.dumps({'version': 1, 'row': {k: row.get(k) for k in
            ('id', 'generation', 'workspace', 'session_id', 'title')}, 'capture': capture}, ensure_ascii=False).encode('utf-8')
        if len(data) > 4 * 1024 * 1024:
            raise ValueError('Recovery draft exceeds the private snapshot limit')
        write_private(path, data)
        return path

    def _read_recovery_archives(self):
        folder = private_dir(self.client.root / 'recovery-drafts')
        entries = []
        for path in sorted(folder.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)[:100]:
            data = json.loads(read_private(path))
            if data.get('version') != 1:
                raise ValueError('Unsupported private draft snapshot version')
            self._validate_recovery_capture(data['row'], data['capture'])
            entries.append({'row': data['row'], 'capture': data['capture'], 'archive': path, 'slot': None,
                            'error': 'Previous draft saved privately. Review or copy it before replacing a newer draft.'})
        return entries

    def _recovery_archives_loaded(self, entries, error):
        if error:
            self.status('Some private recovery drafts could not be read: ' + error)
            return
        for entry in entries:
            key = (entry['row']['id'], entry['row']['generation'])
            self.recovery_drafts.setdefault(key, entry)
        self._render_recovery_drafts()

    def _render_recovery_drafts(self):
        for child in self.recovery_draft_buttons.get_children():
            child.destroy()
        for key, entry in self.recovery_drafts.items():
            button = Gtk.Button(label='Previous draft · ' + (entry['row'].get('title') or 'Conversation'))
            button.get_child().set_ellipsize(Pango.EllipsizeMode.END)
            button.get_child().set_max_width_chars(25)
            button.set_tooltip_text(entry['error'])
            button.connect('clicked', lambda _button, owner=key: self.open_recovery_draft(owner))
            self.recovery_draft_buttons.pack_start(button, False, False, 0)
        self.recovery_draft_buttons.show_all()

    def open_recovery_draft(self, key):
        entry = self.recovery_drafts.get(key)
        if not entry:
            return
        previous = self.workspace.get_child_by_name('recovery-draft')
        if previous:
            # A retained WebKit view belongs to its recovery entry, not the panel.
            old_view = getattr(previous, '_retained_view', None)
            if old_view and old_view.get_parent():
                old_view.get_parent().remove(old_view)
            self.workspace.remove(previous)
            previous.destroy()
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        panel.set_border_width(20)
        title = Gtk.Label(label='Previous run’s draft · ' + (entry['row'].get('title') or 'Conversation'), xalign=0)
        panel.pack_start(title, False, False, 0)
        notice = Gtk.Label(label=entry['error'], xalign=0)
        notice.set_line_wrap(True)
        panel.pack_start(notice, False, False, 0)
        controls = Gtk.Box(spacing=8)
        back = Gtk.Button(label='Return to conversation')
        back.connect('clicked', lambda *_: self.select_conversation(self.active_id) if self.active_id else self.navigate('home'))
        controls.pack_start(back, False, False, 0)
        panel.pack_start(controls, False, False, 0)
        capture = entry.get('capture')
        if capture:
            text = capture['body']['text']
            copy_button = Gtk.Button(label='Copy draft text')
            copy_button.connect('clicked', lambda *_: Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(text, -1))
            controls.pack_start(copy_button, False, False, 0)
            editor = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
            editor.get_buffer().set_text(text)
            scroll = Gtk.ScrolledWindow()
            scroll.add(editor)
            panel.pack_start(scroll, True, True, 0)
            names = [str(item.get('name', 'Attachment')) for item in capture['body']['files'] if isinstance(item, dict)]
            if names:
                files = Gtk.Label(label='Reattach these files to the new run: ' + ', '.join(names), xalign=0)
                files.set_line_wrap(True)
                panel.pack_start(files, False, False, 0)
        elif entry.get('slot') and entry['slot'].studio:
            view = entry['slot'].studio
            if view.get_parent():
                view.get_parent().remove(view)
            panel.pack_start(view, True, True, 0)
            panel._retained_view = view
            self._visibility(entry['slot'], True)
        self.workspace.add_named(panel, 'recovery-draft')
        panel.show_all()
        self.workspace.set_visible_child_name('recovery-draft')

    def _dispose_slot(self, slot):
        for widget in (slot.studio, slot.terminal):
            if widget is not None:
                parent = widget.get_parent()
                if parent:
                    parent.remove(widget)
                widget.destroy()
        slot.studio = slot.terminal = None

    def _close(self, *_):
        if self.closing:
            return True
        dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
                                   buttons=Gtk.ButtonsType.NONE, text='Close Dream?')
        dialog.format_secondary_text('Keep working leaves conversations running in the background. Reopen Dream to reconnect. '
                                     'Stop all ends the conversations listed in this window and Dream’s background '
                                     'service, so the next start uses any updates; it does not unload the engine.')
        dialog.add_buttons('Cancel', Gtk.ResponseType.CANCEL, 'Keep working in background', Gtk.ResponseType.ACCEPT,
                           'Stop all and close', Gtk.ResponseType.REJECT)
        dialog.set_default_response(Gtk.ResponseType.ACCEPT)
        response = dialog.run()
        dialog.destroy()
        if response == Gtk.ResponseType.ACCEPT:
            self.close_background()
        elif response == Gtk.ResponseType.REJECT:
            self._stop_all_close()
        return True

    def close_background(self):
        # Backend PTYs belong to the detached host; destroying VTE only drops a bridge.
        self._save_drafts_before_close(self.destroy)

    def _save_drafts_before_close(self, continuation):
        self.closing = True
        unsaved = [e['slot'] for e in self.recovery_drafts.values() if e.get('slot') and not e.get('archive')]
        views = [c.studio for c in list(self.conversations.values()) + unsaved if c.studio
                 and c.studio.get_uri() and c.studio.get_uri().startswith('http')]
        remaining = set(views)
        failed = []
        def finished(view, saved):
            remaining.discard(view)
            if not saved:
                failed.append(view)
            if remaining or self.stopped:
                return
            if failed:
                dialog = Gtk.MessageDialog(transient_for=self, modal=True,
                    message_type=Gtk.MessageType.WARNING, buttons=Gtk.ButtonsType.NONE,
                    text='Some drafts could not be confirmed saved')
                dialog.format_secondary_text('Keep this window open to copy unsaved text, or close anyway. '
                    'Conversations continue in the background unless you chose Stop all.')
                dialog.add_buttons('Keep window open', Gtk.ResponseType.CANCEL,
                                   'Close anyway', Gtk.ResponseType.ACCEPT)
                response = dialog.run()
                dialog.destroy()
                if response != Gtk.ResponseType.ACCEPT:
                    self.closing = False
                    return
            continuation()
        if not views:
            continuation()
            return
        for view in views:
            self._flush_before_close(view, finished)

    def _flush_before_close(self, view, finished):
        marker = '__dreamClose_' + uuid.uuid4().hex
        script = (f'window[{json.dumps(marker)}]="pending";'
                  'Promise.resolve().then(() => window.DreamDraftPersistence ? '
                  'window.DreamDraftPersistence.flush() : false).then(ok => {'
                  f'window[{json.dumps(marker)}]=ok===true ? "saved" : "failed";'
                  '},()=>{' + f'window[{json.dumps(marker)}]="failed";' + '});')
        view.run_javascript(script, None, None, None)
        started = time.monotonic()
        settled = [False]
        def complete(saved):
            # DREAM-557: once only -- the page's answer, or the deadline below, whichever comes first.
            if not settled[0]:
                settled[0] = True
                finished(view, saved)
        def expire():
            # The page never answered at all (a frozen renderer). The limit used to be checked only inside the
            # page's own answer, so the window could not be closed. Unconfirmed: the draft warning can appear.
            if not self.stopped:
                complete(False)
            return False
        GLib.timeout_add(6000, expire)
        def check():
            if self.stopped or settled[0]:
                return False
            def read(source, result, _data=None):
                try:
                    value = source.run_javascript_finish(result).get_js_value().to_string()
                except GLib.Error:
                    value = 'failed'
                if value == 'pending' and time.monotonic() - started < 5:
                    GLib.timeout_add(100, check)
                else:
                    complete(value == 'saved')
            view.run_javascript(f'window[{json.dumps(marker)}]', None, read, None)
            return False
        GLib.timeout_add(100, check)

    def _stop_all_close(self):
        self._save_drafts_before_close(self._stop_all_saved)

    def _stop_all_saved(self):
        bindings = [c.key for c in self.conversations.values() if c.row.get('state') in LIVE]
        # DREAM-601: a conversation an earlier service left running is listed here as still running, so Stop all
        # ends it too. One the service will not signal keeps the window open once, with the reason.
        leftovers = [c.key for c in self.conversations.values() if leftover_running(c.row)]
        self.closing = True
        def unstopped(row):
            # What keeps the window open once, with the reason: the service will not signal this conversation's
            # process, or (DREAM-610) could not reach everything it started.
            reason = (row or {}).get('error') or ''
            if reason in LEFTOVER_ALIVE - LEFTOVER_STOPPABLE or LEFT_RUNNING in reason:
                return f"{row.get('title') or row.get('id')}: {reason}"
        def stop():
            failures = []
            for binding in bindings:
                try:
                    self.client.stop(*binding)
                except Exception as exc:
                    failures.append(str(exc))
            for binding in leftovers:
                try:
                    reason = unstopped(self.client.stop(*binding, leftover=True))
                    if reason:
                        failures.append(reason)
                except Exception as exc:
                    failures.append(str(exc))
            if not failures:
                # DREAM-435: with nothing running the workspace host exits as well, so the next start runs a host on
                # the current code (one started 11-12 served every later window, and host fixes never arrived).
                # Best effort: the host itself refuses while any conversation process is alive.
                deadline = time.monotonic() + 30
                wanted = {binding[0] for binding in bindings}
                ending = {binding[0] for binding in leftovers}
                covered = dict(bindings + leftovers)
                while True:
                    try:
                        rows = self.client.list().get('sessions', [])
                    except Exception as exc:
                        # DREAM-557: every error here used to be swallowed and the window closed anyway.
                        failures.append('Dream\'s background service did not confirm the stop '
                                        f'({type(exc).__name__}); try again in a moment')
                        break
                    # DREAM-610: Stop all is the owner's Stop for every conversation it covers. If the service
                    # restarted since this window last looked, the stop above reached a service that does not
                    # own that process and left it running; the window then took "not live" for stopped and
                    # closed. Such a conversation now gets the owner's Stop for a leftover, and the window waits
                    # for that answer too: ended, already gone, or refused with its reason.
                    for row in rows:
                        ident = row.get('id')
                        if ident not in covered:
                            continue
                        if ident not in ending and leftover_running(row):
                            ending.add(ident)
                            try:
                                row.update(self.client.stop(ident, covered[ident], leftover=True) or {})
                            except Exception as exc:
                                failures.append(str(exc))
                                continue
                        reason = unstopped(row)
                        if reason:
                            failures.append(reason)
                    if failures:
                        break
                    unended = [row for row in rows if row.get('id') in ending and leftover_running(row)]
                    if all(row.get('state') not in LIVE for row in rows) and not unended:
                        try:
                            self.client.shutdown()       # best effort, as before
                        except Exception:
                            pass
                        break
                    if time.monotonic() >= deadline:
                        # DREAM-557: the window used to close here with work still running. It stays open and
                        # names the conversations it stopped that have not ended. One outside this window does
                        # not hold it: the window closes and the service stays up for that one, as before.
                        still = [str(row.get('title') or row.get('id')) for row in rows
                                 if (row.get('state') in LIVE and row.get('id') in wanted) or row in unended]
                        if still:
                            failures.append(', '.join(still[:4]) + ' had not stopped after 30 seconds; '
                                            'try again in a moment')
                        break
                    time.sleep(0.5)
            return failures
        def done(failures, error):
            if error or failures:
                self.closing = False
                self.rail_message.set_text('Some conversations could not be stopped: ' + (error or '; '.join(failures)))
            else:
                self.destroy()
        self._async(stop, done)

    def _destroy(self, *_):
        # Do not hand managed backend PIDs to legacy teardown. No engine unload,
        # host shutdown, session stop or automatic task replay happens here.
        for slot in self.conversations.values():
            if slot.studio is not self.studio and slot.studio:
                slot.studio.destroy()
            if slot.terminal is not self.terminal and slot.terminal:
                slot.terminal.destroy()
        for entry in self.recovery_drafts.values():
            slot = entry.get('slot')
            if slot and slot.studio:
                slot.studio.destroy()
        self.child_pid = None
        super()._destroy()
