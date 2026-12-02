"""Native engine/workspace selection. All model inspection runs in Dream's venv."""
from __future__ import annotations

import json
import subprocess
import threading
import traceback
from gi.repository import GLib, Gtk, Pango

from .browser import label
from .protocol import recommended_card, refill

# The field names the Advanced grid shows where `name.replace('_', ' ')` would not read well.
FIELD_LABELS = {'temperature': 'Temperature', 'top_k': 'Top-k', 'top_p': 'Top-p', 'min_p': 'Min-p',
                'repeat_penalty': 'Repetition penalty', 'presence_penalty': 'Presence penalty',
                'frequency_penalty': 'Frequency penalty', 'seed': 'Seed', 'stop': 'Stop sequences',
                'prompt_cache': 'Prompt cache', 'thinking': 'Thinking', 'reasoning_effort': 'Reasoning effort',
                'context_overflow': 'Context overflow', 'ctx': 'Context · tokens', 'gpus': 'GPU count',
                'slot_ctx': 'Sub-agent context · tokens', 'parallel': 'Parallel requests',
                'prefill_chunk': 'Prefill chunk · tokens', 'max_tokens': 'Max output · tokens',
                'speculative': 'Speculative decoding', 'spec_k': 'Draft tokens per step',
                'repeat_last_n': 'Repetition window · tokens', 'threads': 'CPU threads'}


def wrapped(text, style='', chars=46):
    """A label that wraps at about `chars` characters and starts at the left. Its minimum width is that too (or its
    text's, when shorter), so a grid or box asks for the height it really takes: a wrapping label measured at its
    narrowest makes the screen leave a tall empty band."""
    widget = label(text, style)
    widget.set_line_wrap(True)
    widget.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
    widget.set_max_width_chars(chars)
    widget.set_width_chars(min(16, len(text)))
    return widget


class Onboarding(Gtk.Box):
    def __init__(self, owner):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.owner = owner
        self.load_only = False   # opened by the sidebar's Load model: local models, loaded without a new conversation
        self.choices = []
        self.settings = None
        self.serial = 0
        self.fields = {}
        self.provider_choices = []
        self.get_style_context().add_class('empty')
        self.set_halign(Gtk.Align.START)
        self.set_hexpand(True)
        self.set_valign(Gtk.Align.FILL)
        self.set_vexpand(True)
        self.set_size_request(360, -1)
        self.connect('size-allocate', self.adapt_layout)
        hero = self.hero = Gtk.Box(spacing=24)
        headings = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        headings.pack_start(label('YOUR WORKSPACE, YOUR MODEL', 'kicker'), False, False, 0)
        self.headline = label('Connect an agent', 'headline')
        headings.pack_start(self.headline, False, False, 0)
        self.introduction = introduction = wrapped('Choose an agent and workspace, then start your conversation.', 'description', 65)
        headings.pack_start(introduction, False, False, 0)
        hero.pack_start(headings, True, True, 0)
        self.pack_start(hero, False, False, 0)
        row = Gtk.Box(spacing=8)
        from .model_chooser import ModelChooser
        self.engines = ModelChooser()
        self.engines.set_hexpand(True)
        self.engines.connect('changed', self.selected)
        row.pack_start(self.engines, True, True, 0)
        self.refresh = Gtk.Button(label='Refresh')
        self.refresh.connect('clicked', lambda _: self.load_catalog())
        row.pack_end(self.refresh, False, False, 0)
        self.agent_label = label('Select Lead-Agent')
        self.pack_start(self.agent_label, False, False, 0)
        self.pack_start(row, False, False, 0)
        library_actions = Gtk.Box(spacing=8)
        self.browse_file = Gtk.Button(label='Choose GGUF file…')
        self.browse_folder = Gtk.Button(label='Choose model folder…')
        self.browse_file.connect('clicked', lambda _: self.browse_model(False))
        self.browse_folder.connect('clicked', lambda _: self.browse_model(True))
        library_actions.pack_start(self.browse_file, False, False, 0)
        library_actions.pack_start(self.browse_folder, False, False, 0)
        self.library_actions = library_actions
        self.pack_start(library_actions, False, False, 0)
        self.locations = Gtk.Expander(label='Library locations & discovery')
        self.location_text = wrapped('Refresh checks configured model locations and mounted drives. Choosing a file reads local metadata; nothing is uploaded.', 'muted', 92)
        self.locations.add(self.location_text)
        self.pack_start(self.locations, False, False, 0)
        self.file_details = Gtk.Expander(label='Selected model details')
        self.file_text = wrapped('', 'muted', 90)
        self.file_text.set_selectable(True)
        self.file_details.add(self.file_text)
        self.pack_start(self.file_details, False, False, 0)
        self.note = label('', 'muted')
        self.note.set_line_wrap(True)
        self.note.set_max_width_chars(48)
        self.pack_start(self.note, False, False, 0)
        self.clm_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.clm_toggle = Gtk.CheckButton(label='Chat: Ctx Rewrite')
        self.clm_toggle.get_accessible().set_name('Chat: Ctx Rewrite')
        self.clm_note = wrapped('', 'muted', 92)
        self.clm_box.pack_start(self.clm_toggle, False, False, 0)
        self.clm_box.pack_start(self.clm_note, False, False, 0)
        self.clm_options = Gtk.Box(spacing=8)
        self.clm_manager = Gtk.ComboBoxText()
        for key, title in (('self', 'Main model'), ('companion', 'Companion')):
            self.clm_manager.append(key, title)
        self.clm_manager.set_active_id('self')
        self.clm_manager.get_accessible().set_name('Context rewrite manager')
        self.clm_schedule = Gtk.ComboBoxText()
        for key, title in (('manual', 'Manual — review when asked'), ('auto', 'Auto'),
                           ('turn', 'Every completed turn'), ('step', 'Every model step'), ('threshold', 'At the saved token count')):
            self.clm_schedule.append(key, title)
        self.clm_schedule.set_active_id('auto')
        self.clm_schedule.get_accessible().set_name('Context rewrite schedule')
        self.clm_options.pack_start(self.clm_manager, False, False, 0)
        self.clm_options.pack_start(self.clm_schedule, False, False, 0)
        self.clm_box.pack_start(self.clm_options, False, False, 0)
        self.clm_toggle.connect('toggled', lambda *_: self.clm_options.set_sensitive(
            self.clm_available() and self.clm_toggle.get_active()))
        self.bots_clm_edited = False
        self.bots_clm_filling = False
        self.bots_clm_toggle = Gtk.CheckButton(label='Bots: context rewriting (separate from Chat)')
        self.bots_clm_toggle.get_accessible().set_name('Bots: context rewriting')
        self.bots_clm_toggle.connect('toggled', self.bots_clm_changed)
        self.bots_clm_note = wrapped('', 'muted', 92)
        self.clm_box.pack_start(self.bots_clm_toggle, False, False, 0)
        self.clm_box.pack_start(self.bots_clm_note, False, False, 0)
        self.pack_start(self.clm_box, False, False, 0)
        self.reset_clm()
        # DREAM-439 (owner, 2026-11-14): the model is always chosen from the list below, never typed. This entry only
        # holds the chosen ID for the launch and limit preview; it is not packed, so it is never shown.
        self.main_model = Gtk.Entry()
        self.main_model.get_accessible().set_name('Selected model')
        self.main_model.set_no_show_all(True)
        self.main_model_label = label('Model')
        self.pack_start(self.main_model_label, False, False, 0)
        self.provider_catalog_serial = 0
        self.provider_catalog_filling = False
        self.provider_models = []
        self.provider_model_row = Gtk.Box(spacing=8)
        self.provider_model_select = Gtk.ComboBoxText()
        self.provider_model_select.get_accessible().set_name('Provider model')
        self.provider_model_select.connect('changed', self.provider_model_selected)
        self.provider_model_refresh = Gtk.Button(label='Refresh models')
        self.provider_model_refresh.connect('clicked', self.refresh_provider_models)
        self.provider_model_row.pack_start(self.provider_model_select, True, True, 0)
        self.provider_model_row.pack_start(self.provider_model_refresh, False, False, 0)
        self.provider_model_row.show_all()            # DREAM-486: realize picker + Refresh so set_visible reveals them
        self.provider_model_row.set_no_show_all(True)
        self.pack_start(self.provider_model_row, False, False, 0)
        self.provider_model_note = wrapped('', 'muted', 80)
        self.provider_model_note.set_no_show_all(True)
        self.pack_start(self.provider_model_note, False, False, 0)
        self.main_effort = Gtk.ComboBoxText()
        self.main_effort.get_accessible().set_name('Main reasoning effort')
        self.main_effort.connect('changed', self.provider_effort_selected)
        self.main_effort_label = label('Main reasoning effort')
        self.pack_start(self.main_effort_label, False, False, 0)
        self.pack_start(self.main_effort, False, False, 0)
        self.effort_note = label('', 'muted')
        self.effort_note.set_line_wrap(True)
        self.effort_note.set_max_width_chars(48)
        self.pack_start(self.effort_note, False, False, 0)
        self.limit_values = {}
        self.limit_snapshot = None
        self.limit_timer = None
        self.limit_filling = False
        self.limit_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.limit_box.pack_start(label('Conversation limits', 'description'), False, False, 0)
        self.limit_row = Gtk.Box(spacing=18)
        self.limit_box.pack_start(self.limit_row, False, False, 0)
        self.limit_more = Gtk.Expander(label='Profile and run limits')
        extra = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.limit_more.add(extra)
        self.limit_profile = Gtk.ComboBoxText()
        for key in ('auto', 'lean', 'balanced', 'frontier'):
            self.limit_profile.append(key, key.capitalize())
        self.limit_profile.get_accessible().set_name('Conversation profile')
        extra.pack_start(label('Profile'), False, False, 0)
        extra.pack_start(self.limit_profile, False, False, 0)
        self.limit_profile_source = wrapped('', 'muted', 80)
        extra.pack_start(self.limit_profile_source, False, False, 0)
        self.limit_fields, self.limit_sources = {}, {}
        for key, title in (('context_limit', 'Context · tokens'), ('output_tokens', 'Output · tokens'),
                           ('max_run_tools', 'Tool calls per run'), ('idle_timeout_s', 'Idle timeout · seconds')):
            entry = Gtk.Entry()
            entry.set_input_purpose(Gtk.InputPurpose.NUMBER)
            entry.get_accessible().set_name(title)
            if key == 'idle_timeout_s':
                entry.set_placeholder_text('Unlimited for frontier models')
            self.limit_fields[key] = entry
            self.limit_sources[key] = wrapped('', 'muted', 45)
            field_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            field_box.pack_start(label(title), False, False, 0)
            field_box.pack_start(entry, False, False, 0)
            field_box.pack_start(self.limit_sources[key], False, False, 0)
            if key in ('context_limit', 'output_tokens'):
                self.limit_row.pack_start(field_box, True, True, 0)
            else:
                extra.pack_start(field_box, False, False, 0)
            entry.connect('changed', lambda field, name=key: self.limit_changed(name, field.get_text()))
        self.limit_box.pack_start(self.limit_more, False, False, 0)
        self.limit_note = wrapped('', 'muted', 80)
        self.limit_box.pack_start(self.limit_note, False, False, 0)
        self.limit_reset = Gtk.Button(label='Use model context and profile defaults')
        self.limit_reset.connect('clicked', self.reset_limits)
        self.limit_box.pack_start(self.limit_reset, False, False, 0)
        self.limit_box.show_all()
        self.limit_box.set_no_show_all(True)
        self.limit_box.hide()
        self.pack_start(self.limit_box, False, False, 0)
        self.limit_profile.connect('changed', lambda field: self.limit_changed('profile', field.get_active_id()))
        self.main_model.connect('changed', self.queue_limits)
        self.accounts = Gtk.Button(label='Accounts and API keys…')
        self.accounts.connect('clicked', lambda _: owner.open_accounts())
        self.pack_start(self.accounts, False, False, 0)
        self.folder_label = label('Workspace folder')
        self.pack_start(self.folder_label, False, False, 0)
        self.folder = Gtk.FileChooserButton(title='Choose your workspace', action=Gtk.FileChooserAction.SELECT_FOLDER)
        self.folder.set_current_folder(owner.cwd)
        self.folder.set_filename(owner.cwd)
        self.folder.connect('file-set', self.queue_limits)
        self.pack_start(self.folder, False, False, 0)
        self.summary = label('', 'description')
        self.summary.set_line_wrap(True)
        self.summary.set_max_width_chars(48)
        self.pack_start(self.summary, False, False, 0)
        # DREAM-179: the model's mode and effort, with the card's recommended sampling per mode. Both drive the
        # Advanced thinking / reasoning_effort rows, which stay the launch's source of truth.
        self.modes = self.active_mode = None
        self.mode_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.mode_row = row = Gtk.Box(spacing=8)
        self.mode_think = Gtk.RadioButton(label='Thinking', draw_indicator=False)
        self.mode_instruct = Gtk.RadioButton(label='Instruct', group=self.mode_think, draw_indicator=False)
        self.mode_think.connect('toggled', self.mode_toggled)
        self.mode_effort = Gtk.ComboBoxText()
        self.mode_effort.get_accessible().set_name('Model reasoning effort')
        self.mode_effort.connect('changed', lambda f: self.mirror('reasoning_effort', f))
        self.mode_label, self.effort_label = label('Mode'), label('Effort')
        for widget in (self.mode_label, self.mode_think, self.mode_instruct, self.effort_label, self.mode_effort):
            row.pack_start(widget, False, False, 0)
        self.mode_box.pack_start(row, False, False, 0)
        self.advanced = Gtk.Expander(label='Advanced model settings')
        self.grid = Gtk.Grid(column_spacing=16, row_spacing=8)
        self.advanced.add(self.grid)
        # The owner's plan of 2026-10-01: the model card's recommendations as a card to the RIGHT of the mode row and
        # the Advanced fields (render_card), with the load screen's notes, instead of small lines above and below them.
        self.model_area = Gtk.Box(spacing=28)
        self.fields_column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.fields_column.pack_start(self.mode_box, False, False, 0)
        self.fields_column.pack_start(self.advanced, False, False, 0)
        self.model_area.pack_start(self.fields_column, True, True, 0)
        self.card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.card.get_style_context().add_class('rec-card')
        self.card.set_valign(Gtk.Align.START)
        self.card.set_size_request(330, -1)
        self.model_area.pack_start(self.card, True, True, 0)
        self.pack_start(self.model_area, False, False, 0)
        actions = Gtk.Box(spacing=10)
        actions.get_style_context().add_class("launch-actions")
        self.actions = actions
        self.cancel = Gtk.Button(label='Back')
        self.cancel.connect('clicked', lambda _: owner.cancel_setup())
        actions.pack_start(self.cancel, False, False, 0)
        self.start = Gtk.Button(label='Start conversation')
        self.start.get_style_context().add_class('suggested-action')
        self.start.connect('clicked', self.launch)
        actions.pack_start(self.start, False, False, 0)
        self.reset = Gtk.Button(label='Use recommendations')
        self.reset.connect('clicked', self.reset_settings)
        actions.pack_start(self.reset, False, False, 0)
        terminal = Gtk.Button(label='Open Terminal')
        terminal.connect('clicked', lambda _: owner.open_terminal())
        actions.pack_start(terminal, False, False, 0)
        self.pack_start(actions, False, False, 0)
        self.reorder_child(actions, self.get_children().index(self.model_area))
        self.message = label('Finding installed agents and local models…', 'description')
        self.message.set_line_wrap(True)
        self.message.set_max_width_chars(48)
        self.spinner = Gtk.Spinner()
        self.spinner.set_valign(Gtk.Align.START)
        status = Gtk.Box(spacing=10)
        status.pack_start(self.spinner, False, False, 0)
        status.pack_start(self.message, True, True, 0)
        self.pack_start(status, False, False, 0)
        status.show_all()
        status.set_no_show_all(True)
        self.message.connect('notify::label', lambda *_: status.set_visible(bool(self.message.get_text())))
        self.reorder_child(status, self.get_children().index(self.locations))
        self.start.set_sensitive(False)
        self.file_details.set_no_show_all(True)
        self.file_text.show()

    def do_get_preferred_width(self):
        minimum, _natural = Gtk.Box.do_get_preferred_width(self)
        return minimum, max(minimum, 1190)

    def adapt_layout(self, _widget, allocation):
        self.hero.set_orientation(Gtk.Orientation.VERTICAL if allocation.width < 760 else Gtk.Orientation.HORIZONTAL)
        if hasattr(self, 'limit_row'):
            self.limit_row.set_orientation(Gtk.Orientation.VERTICAL if allocation.width < 760 else Gtk.Orientation.HORIZONTAL)
        if hasattr(self, 'model_area'):
            narrow = allocation.width < 960
            self.model_area.set_orientation(Gtk.Orientation.VERTICAL if narrow else Gtk.Orientation.HORIZONTAL)
            self.fields_column.set_size_request(-1, -1)
            self.actions.set_orientation(Gtk.Orientation.VERTICAL if allocation.width < 620 else Gtk.Orientation.HORIZONTAL)

    def browse_model(self, folder=False):
        dialog = Gtk.FileChooserDialog(title='Choose model folder' if folder else 'Choose GGUF model',
                                       transient_for=self.get_toplevel(),
                                       action=Gtk.FileChooserAction.SELECT_FOLDER if folder else Gtk.FileChooserAction.OPEN)
        dialog.add_buttons('Cancel', Gtk.ResponseType.CANCEL, 'Choose', Gtk.ResponseType.ACCEPT)
        if not folder:
            models = Gtk.FileFilter()
            models.set_name('GGUF models')
            models.add_pattern('*.gguf')
            models.add_pattern('*.GGUF')
            dialog.add_filter(models)
        response = dialog.run()
        path = dialog.get_filename()
        dialog.destroy()
        if response == Gtk.ResponseType.ACCEPT and path:
            self.message.set_text('Reading local model metadata…')
            self.query('inspect', self.browsed_model, path)

    def browsed_model(self, data):
        choice = data['choice']
        found = next((i for i, row in enumerate(self.choices) if row.get('path') == choice['path']), None)
        if found is None:
            self.choices.append(choice)
            found = len(self.choices) - 1
        else:
            self.choices[found] = choice
        self._browsed_settings = (choice['path'], data['settings'])
        self.engines.set_choices(self.choices)
        self.engines.set_active(found)

    def query(self, action, callback, *args):
        # Catalog callbacks have their own provider/transport generation fence.
        # A concurrent limits edit must not strand the catalog's refresh state.
        serial = None
        if action != 'models':
            self.serial += 1
            serial = self.serial
        self.start.set_sensitive(False)
        if action != 'models':
            self.spinner.start()
        def work():
            try:
                result = subprocess.run([self.owner.python, '-m', 'dream.desktop.startup', action, *args],
                                        cwd=self.owner.cwd, env=self.owner.child_env(), capture_output=True,
                                        text=True, timeout=120)
                data = json.loads(result.stdout)
                if result.returncode and 'error' not in data:
                    data = {'error': result.stderr[-1500:] or 'Could not inspect model settings.'}
            except Exception as exc:
                data = {'error': str(exc)}
            def finish():
                if self.owner.stopped or (serial is not None and serial != self.serial):
                    return False
                if action != 'models':
                    self.spinner.stop()
                    self.engines.set_sensitive(True)
                if data.get('error') and action != 'models':
                    if action == 'catalog':
                        self.provider_model_refresh.set_sensitive(True)
                    self.message.set_text(data['error'] + ' Refresh to retry.')
                else:
                    try:
                        callback(data)
                    except Exception:
                        self.inspection_failed()
                return False
            GLib.idle_add(finish)
        threading.Thread(target=work, daemon=True).start()

    def load_catalog(self):
        self.provider_catalog_serial += 1
        self.message.set_text('Refreshing local model locations… No weights are loaded or uploaded.')
        self.engines.set_sensitive(False)
        self.query('catalog', self.catalog_loaded)

    def set_load_only(self, on):
        """The sidebar's Load model (2026-10-10): this selector loads a local model for the open session and its
        terminals, and starts no conversation."""
        self.load_only = bool(on)
        self.headline.set_text('Load a model' if self.load_only else 'Connect an agent')
        self.agent_label.set_text('Local model' if self.load_only else 'Select Lead-Agent')
        self.introduction.set_text(
            'Choose local weights and review their settings. Loading begins only when you confirm.'
            if self.load_only else 'Choose an agent and workspace, then start your conversation.')
        for widget in (self.folder_label, self.folder):
            widget.set_visible(not self.load_only or not self.owner.running)
        self.accounts.set_visible(not self.load_only)
        self.library_actions.set_visible(self.load_only)
        self.locations.set_visible(self.load_only)
        self.reset_clm()

    def clm_available(self):
        """CLM is an explicit conversation choice, never a weights-load setting."""
        index = self.engines.get_active()
        choice = self.choices[index] if 0 <= index < len(self.choices) else {}
        return (not self.load_only and (
            choice.get('provider') == 'machx' and choice.get('kind') in ('local', 'attach')
            or choice.get('kind') == 'provider' and (choice.get('shared_signin') is True
                or choice.get('provider') in ('openai', 'xai'))))

    def begin_selection(self):
        """Start a fresh chooser draft; Refresh within that draft keeps edits."""
        self.bots_clm_edited = False
        self.reset_clm()

    def saved_clm(self):
        """DREAM-827: the context-rewrite defaults saved in Settings. The chooser starts from them: it used to start
        from Off every time, so the saved switch never decided a conversation started here and the owner ticked the
        box at every launch (2026-12-01: [feedback])."""
        from ..core import settings
        try:
            return settings.context_policy()
        except Exception:  # noqa: BLE001 — an unreadable settings file must not stop the chooser opening
            return dict(settings.CONTEXT_DEFAULTS)

    def reset_clm(self):
        saved = self.saved_clm()
        on = bool(saved.get('context_self_edit') is True and self.clm_available()
                  and not getattr(self, 'load_only', False))
        self.clm_toggle.set_active(on)
        self.clm_toggle.set_sensitive(self.clm_available())
        self.clm_options.set_sensitive(on)
        manager, schedule = saved.get('context_manager'), saved.get('context_schedule')
        self.clm_manager.set_active_id(manager if manager in ('self', 'companion') else 'self')
        self.clm_schedule.set_active_id(
            schedule if schedule in ('manual', 'auto', 'turn', 'step', 'threshold') else 'auto')
        if self.load_only:
            text = 'Off. Choose CLM when starting an agent. Loading weights does not change the active conversation.'
        elif self.clm_available():
            text = ('This conversation only. Review and rewrite the working context Markdown file; '
                    'owner and system instructions stay protected. Reviews use model requests and may cost tokens. '
                    'Change Off, Auto, Manual, Every turn or the token threshold beside ctx in Chat; '
                    'its settings show the manager, file and results. Durable Memories are separate.')
        else:
            text = ('Select a local or shared-sign-in agent for context rewriting. '
                    'Native SDK/CLI sessions do not expose their context to Dream.')
        self.clm_note.set_text(text)
        self.clm_toggle.get_accessible().set_description(text)
        index = self.engines.get_active()
        self.bots_clm_toggle.set_sensitive(not self.load_only and 0 <= index < len(self.choices))
        bots_text = ('Saved bot setting. Loading weights does not change it. Choose Bots CLM when starting an agent.'
                     if self.load_only else
                     'Saved separately for bots, including shared-sign-in agents. Takes effect between turns; Chat is unchanged.')
        self.bots_clm_note.set_text(bots_text)
        self.bots_clm_toggle.get_accessible().set_description(bots_text)

    def bots_clm_changed(self, *_):
        if not self.bots_clm_filling:
            self.bots_clm_edited = True

    def catalog_loaded(self, data):
        self.provider_choices = data.get('provider_choices', [])
        if not self.bots_clm_edited:
            self.bots_clm_filling = True
            try:
                self.bots_clm_toggle.set_active(data.get('bots_context_self_edit') is True)
            finally:
                self.bots_clm_filling = False
        old_path = self.choices[self.engines.get_active()].get('id') if 0 <= self.engines.get_active() < len(self.choices) else None
        self.choices = ([c for c in data['choices'] if c['kind'] == 'local'] if getattr(self, 'load_only', False)
                        else data['choices'])
        self.engines.set_choices(self.choices)
        discovery = data.get('discovery') or {}
        if discovery:
            self.location_text.set_text('\n\n'.join(str(discovery.get(key, '')) for key in ('scope', 'refresh', 'privacy')) + '\n\n' + '\n'.join(str(path) for path in discovery.get('roots', [])))
        preferred = next((i for i, c in enumerate(self.choices) if c['ready']), -1)
        if old_path:
            preferred = next((i for i, c in enumerate(self.choices) if c.get('id') == old_path), preferred)
        self.engines.set_active(preferred)
        if preferred == -1:
            self.message.set_text('No local models found. Choose a GGUF file or model folder, then review its settings.'
                                  if self.load_only else 'No ready agent found. Open Accounts and API keys, then refresh.')

    @staticmethod
    def fill_effort(field, choice, saved=None):
        field.remove_all()
        field.append('', 'Provider default effort')
        levels = choice.get('efforts', [])
        for effort in levels:
            field.append(effort, effort)
        if saved and saved not in levels:
            field.append(saved, f'{saved} (saved, support unverified)')
        field.set_active_id(saved or '')

    def provider_model_valid(self):
        index = self.engines.get_active()
        if not 0 <= index < len(self.choices) or self.choices[index]['kind'] != 'provider':
            return True
        chosen = self.provider_model_select.get_active_id()
        model = self.main_model.get_text().strip()
        if chosen == '__saved__' or ((self.choices[index].get('shared_signin')
                or self.choices[index]['provider'] in ('openai', 'xai', 'copilot')) and not model):
            return False
        effort = self.main_effort.get_active_id()
        levels = next((row.get('efforts', []) for row in self.provider_models if row['id'] == model), [])
        return not effort or effort in levels

    def provider_effort_selected(self, *_):
        if getattr(self, 'provider_catalog_filling', False):
            return
        index = self.engines.get_active()
        if 0 <= index < len(self.choices) and self.choices[index]['kind'] == 'provider':
            self.start.set_sensitive(bool(self.limit_snapshot and self.choices[index]['ready'] and self.provider_model_valid()))

    def provider_model_selected(self, *_):
        if self.provider_catalog_filling:
            return
        selected = self.provider_model_select.get_active_id()
        if selected not in (None, '__saved__'):
            self.main_model.set_text(selected)
        self.queue_limits()

    def refresh_provider_models(self, *_):
        index = self.engines.get_active()
        if not 0 <= index < len(self.choices) or self.choices[index]['kind'] != 'provider':
            return
        choice = self.choices[index]
        identity = (choice['id'], choice['provider'], bool(choice.get('shared_signin')))
        self.provider_catalog_serial += 1
        serial = self.provider_catalog_serial
        self.provider_model_refresh.set_sensitive(False)
        self.provider_model_note.set_text('Loading provider model catalog…')
        payload = json.dumps({'provider': choice['provider'], 'transport': self.provider_transport(choice)})
        if self.limit_timer:
            GLib.source_remove(self.limit_timer)
            self.limit_timer = None
        def finish(data):
            current = self.engines.get_active()
            if serial != self.provider_catalog_serial or not 0 <= current < len(self.choices):
                return
            entry = self.choices[current]
            if identity == (entry['id'], entry['provider'], bool(entry.get('shared_signin'))):
                self.provider_models_loaded(data)
        self.query('models', finish, payload)

    @staticmethod
    def provider_transport(choice):
        return 'shared' if choice.get('shared_signin') or choice['provider'] in ('openai', 'xai', 'copilot') else 'native'

    def known_provider_models(self):
        # Dream's known list for the selected cloud provider, read locally; no provider is contacted.
        index = self.engines.get_active()
        if not 0 <= index < len(self.choices) or self.choices[index]['kind'] != 'provider':
            return []
        choice = self.choices[index]
        try:
            from ..core.model_picker import known_models
            return known_models(choice['provider'], self.provider_transport(choice))
        except Exception:
            return []

    def provider_models_loaded(self, data):
        self.provider_catalog_filling = True
        try:
            # DREAM-439: a model is never typed. When the provider's own list is unavailable or empty, Dream's
            # known models for that provider are offered instead, marked as suggestions.
            models = data.get('models') or []
            suggested = not models
            if suggested:
                models = data.get('fallback') or self.known_provider_models()
            self.provider_models = models
            current = self.main_model.get_text().strip()
            self.provider_model_select.remove_all()
            self.provider_model_select.append('', 'Provider default')
            for row in self.provider_models:
                self.provider_model_select.append(row['id'], (row.get('label') or row['id']) + (' · suggested' if suggested else ''))
            present = any(row['id'] == current for row in self.provider_models)
            if current and not present:
                self.provider_model_select.append('__saved__', current + ' — saved, not listed')
            self.provider_model_select.set_active_id(current if present else '__saved__' if current else '')
            index = self.engines.get_active()
            # DREAM-485: a shared account defaulted to the invalid "Provider default", so Start stayed greyed
            # with "Choose a model from this provider's list" and a frontier chat looked impossible to start.
            # When nothing is saved and the provider's own (non-suggested) catalog has models, pre-select the
            # first so Start works at once; the owner can still open the list and change it.
            choice = self.choices[index] if 0 <= index < len(self.choices) else {}
            if ((choice.get('shared_signin') or choice.get('provider') in ('openai', 'xai', 'copilot'))
                    and not current and not suggested and self.provider_models):
                self.main_model.set_text(self.provider_models[0]['id'])
                self.provider_model_select.set_active_id(self.provider_models[0]['id'])
            metadata = next((row for row in self.provider_choices if row['key'] == self.choices[index]['provider']), None)
            if metadata is not None:
                metadata['models'], metadata['efforts'] = self.provider_models, []
            if suggested and self.provider_models:
                note = ((data.get('error') or "The provider's own model list could not be read.") +
                        " Showing Dream's known models for this provider; access is checked when it runs.")
            else:
                note = data.get('error') or ('Cached models; account access is not checked.' if data.get('state') == 'cached'
                                             else 'Provider model catalog. Choose a model; effort options follow that model.')
            self.provider_model_note.set_text(note)
            self.provider_model_refresh.set_sensitive(True)
        finally:
            self.provider_catalog_filling = False
        self.queue_limits()

    def selected(self, *_):
        self.serial += 1
        self.provider_catalog_serial += 1
        self.provider_models = []
        self.reset_clm()
        self.spinner.stop()
        self.engines.set_sensitive(True)
        self.settings = None
        self.limit_snapshot = None
        self.limit_values = {}
        self.limit_box.hide()
        if self.limit_timer:
            GLib.source_remove(self.limit_timer)
            self.limit_timer = None
        self.advanced.hide()
        self.reset.hide()
        self.mode_box.hide()
        self.card.hide()
        self.summary.set_text('')
        index = self.engines.get_active()
        provider_selected = 0 <= index < len(self.choices) and self.choices[index]['kind'] == 'provider'
        self.provider_model_row.set_visible(provider_selected)
        self.provider_model_note.set_visible(provider_selected)
        # DREAM-754: set_running turns this off while nothing is chosen, so choosing a provider has to turn it back on.
        self.provider_model_select.set_sensitive(provider_selected and not getattr(self, 'launching', False))
        if not 0 <= index < len(self.choices):
            self.start.set_sensitive(False)
            self.note.set_text('')
            self.effort_note.set_text('')
            for widget in (self.main_model_label, self.main_model, self.main_effort_label,
                           self.main_effort, self.effort_note, self.file_details):
                widget.hide()
            self.start.set_label('Load model' if self.load_only and self.owner.running else
                                 'Load model and start' if self.load_only else 'Start conversation')
            return
        choice = self.choices[index]
        self.main_model_label.set_visible(choice['kind'] == 'provider')
        for widget in (self.library_actions, self.locations):
            widget.set_visible(self.load_only or choice['kind'] == 'local')
        self.file_details.set_visible(choice['kind'] == 'local')
        self.file_text.set_text(choice.get('path', '') + ('\nIdentity from ' + choice['metadata_source'] if choice.get('metadata_source') else ''))
        self.main_model.set_text(choice.get('model') or '')
        self.main_model.set_sensitive(choice['kind'] == 'provider')
        self.main_model.set_placeholder_text('Selected local weights' if choice['kind'] == 'local'
                                             else 'Blank uses the provider default')
        metadata = next((c for c in self.provider_choices if c['key'] == choice['provider']), {})
        saved_effort = None
        self.fill_effort(self.main_effort, metadata)
        self.main_effort.set_sensitive(choice['kind'] == 'provider' and bool(metadata.get('efforts') or saved_effort))
        for widget in (self.main_effort_label, self.main_effort, self.effort_note):   # local: Mode/Effort below
            widget.set_visible(choice['kind'] != 'local')
        self.effort_note.set_text('Choose local reasoning effort in Advanced model settings below.'
                                 if choice['kind'] == 'local' else 'Uses the running model\'s current effort.'
                                 if choice['kind'] == 'attach' else metadata.get('effort_note', ''))
        self.note.set_text(choice['note'])
        self.message.set_text('')
        self.start.set_sensitive(choice['ready'])
        self.start.set_label('Load model' if getattr(self, 'load_only', False) else
                             'Connect to running model' if choice['kind'] == 'attach' else 'Start conversation')
        if choice['kind'] == 'provider':
            self.limit_box.show()
            self.refresh_provider_models()
        if choice['kind'] == 'local':
            self.message.set_text('Reading recommendations and saved settings. No weights are loaded yet…')
            cached = getattr(self, '_browsed_settings', None)
            self._browsed_settings = None
            if cached and cached[0] == choice['path']:
                self.settings_loaded(cached[1])
            else:
                self.query('settings', self.settings_loaded, choice['path'])

    def limit_changed(self, key, raw):
        if self.limit_filling:
            return
        self.limit_values[key] = raw
        self.queue_limits()

    def queue_limits(self, *_):
        if self.limit_filling:
            return
        index = self.engines.get_active()
        if not 0 <= index < len(self.choices) or self.choices[index]['kind'] != 'provider':
            return
        self.limit_snapshot = None
        self.spinner.stop()
        self.start.set_sensitive(False)
        self.serial += 1  # invalidate an in-flight preview immediately, before the debounce
        if self.limit_timer:
            GLib.source_remove(self.limit_timer)
        self.limit_timer = GLib.timeout_add(300, self.read_limits)

    def read_limits(self):
        self.limit_timer = None
        index = self.engines.get_active()
        if not 0 <= index < len(self.choices) or self.choices[index]['kind'] != 'provider':
            return False
        choice = dict(self.choices[index], model=self.main_model.get_text().strip() or None)
        metadata = next((entry for entry in self.provider_choices if entry['key'] == choice['provider']), {})
        selected_model = next((entry for entry in metadata.get('models', [])
                               if entry['id'] == choice['model']), {})
        if metadata.get('models'):
            previous_effort = self.main_effort.get_active_id()
            supported = selected_model.get('efforts', [])
            self.provider_catalog_filling = True
            try:
                self.fill_effort(self.main_effort, selected_model, previous_effort)
            finally:
                self.provider_catalog_filling = False
            self.main_effort.set_sensitive(bool(supported) or bool(previous_effort))
        try:
            values = {key: str(raw) if key == 'profile' else (None if raw is None or str(raw).strip().lower() in {'', 'none', 'off'} else float(raw)) if key == 'idle_timeout_s' else int(raw)
                      for key, raw in self.limit_values.items()}
            if any(not value or (key != 'profile' and (value <= 0 or value > 2**53-1))
                   for key, value in values.items() if key != 'idle_timeout_s' or value is not None):
                raise ValueError('Limits must be positive numbers.')
        except (TypeError, ValueError, OverflowError):
            self.message.set_text('Enter positive numbers for conversation limits. Context must be at least 2,048.')
            self.start.set_sensitive(False)
            return False
        self.message.set_text('Checking conversation limits. No model is contacted.')
        payload = dict(choice=choice, workspace=self.folder.get_filename() or self.owner.cwd, limits=values)
        self.query('limits', lambda data: self.limits_loaded(data, values), json.dumps(payload))
        return False

    def limits_loaded(self, data, values):
        self.limit_filling = True
        try:
            self.limit_snapshot = data
            self.limit_values = values
            self.limit_profile.set_active_id(data['profile'])
            self.limit_profile_source.set_text(data['profile_source'] + ' · using ' + data['resolved_profile'])
            for key, field in self.limit_fields.items():
                shown = values.get(key, data['fields'][key]['value'])
                field.set_text('' if shown is None else str(shown))
                value = data['fields'][key]['value']
                self.limit_sources[key].set_text(('Unlimited · ' if value is None else f"Effective {value:,} · ") + data['fields'][key]['source'])
            self.limit_note.set_text(data['note'] + '\nChanges apply to this conversation. Saved defaults stay unchanged.')
            self.message.set_text('')
            index = self.engines.get_active()
            self.start.set_sensitive(self.choices[index]['ready'] and self.provider_model_valid())
        finally:
            self.limit_filling = False

    def reset_limits(self, *_):
        if self.limit_snapshot:
            self.limit_values = dict(self.limit_snapshot['recommended'])
            self.queue_limits()

    def inspection_failed(self):
        """A failed UI callback must not leave a partial form that can launch."""
        traceback.print_exc()
        self.settings = None
        self.limit_snapshot = None
        self.spinner.stop()
        self.engines.set_sensitive(True)
        self.start.set_sensitive(False)
        self.summary.set_text('')
        for widget in (self.advanced, self.reset, self.mode_box, self.card):
            widget.hide()
        self.message.set_text('Could not display model information. Refresh to retry.')

    def settings_loaded(self, data):
        # Browsed files reuse their inspected payload directly; protect that path
        # as well as the asynchronous query callback.
        self.start.set_sensitive(False)
        try:
            self.settings = data
            self.fill_settings(data['selection'])
            self.fill_mode()
            self.summary.set_text(f"Context {data['selection']['ctx']:,} · GPUs {data['selection']['gpus'] or 'auto'}\n"
                                  + data['sources']['ctx'] + self.lanes_warning())
            self.message.set_text('')                 # the notes are in the card (render_card)
            self.show_fields()
            self.reset.show()
            self.start.set_sensitive(True)
            self.start.set_label('Load model' if getattr(self, 'load_only', False) and self.owner.running else 'Load model and start')
        except Exception:
            self.inspection_failed()

    def fill_settings(self, selection):
        for child in self.grid.get_children():
            self.grid.remove(child)
        self.fields, self.source_labels, self.back_buttons = {}, {}, {}
        controls = [dict(name='ctx', kind='int', hint='Conversation context length'),
                    dict(name='gpus', kind='int', hint='GPU count; default = automatic'), *self.settings['controls']]
        for row, control in enumerate(controls):
            name = control['name']
            value = selection.get(name) if name in ('gpus', 'ctx') else selection['options'][name]
            choices = list(control.get('choices') or [])
            if control['kind'] == 'bool':
                choices = ['on', 'off'] + (['default'] if value is None else [])
            if choices:
                field = Gtk.ComboBoxText()
                for option in choices:
                    field.append_text(option)
                shown = 'default' if value is None else 'on' if value is True else 'off' if value is False else value
                field.set_active(choices.index(shown) if shown in choices else 0)
            else:
                field = Gtk.Entry()
                field.set_text('default' if value is None else json.dumps(value) if isinstance(value, list) else str(value))
            field.set_tooltip_text(control['hint'])
            field.get_accessible().set_name(FIELD_LABELS.get(name, name.replace('_', ' ').capitalize()))
            self.grid.attach(label(FIELD_LABELS.get(name, name.replace('_', ' ')), 'field-name'), 0, row, 1, 1)
            self.grid.attach(field, 1, row, 1, 1)
            text = self.settings['sources'].get(name, control.get('source', ''))
            # The card names the model card's page once; a row says where its value came from in a word or two.
            source = wrapped('Model card' if text.startswith('Model card · ') else text, 'source', 34)
            self.fields[name], self.source_labels[name] = (field, control), source
            field.set_tooltip_text(control['hint'] + '\n' + text)
            field.set_hexpand(True)
            if isinstance(field, Gtk.Entry):
                field.set_width_chars(12)
            field.connect('changed', lambda *_: self.refresh_facts())
            # DREAM-698: a field that differs from the recommendation shows a one-click way back on its row.
            back = Gtk.Button(label='↺')
            back.get_style_context().add_class('flat')
            back.set_no_show_all(True)
            back.get_accessible().set_name('Back to the recommendation: '
                                           + FIELD_LABELS.get(name, name.replace('_', ' ').capitalize()))
            back.connect('clicked', lambda *_, name=name: self.restore_field(name))
            self.grid.attach(back, 2, row, 1, 1)
            self.back_buttons[name] = back
            field.connect('changed', lambda *_, name=name: self.mark_changed(name))
        for name in self.fields:
            self.mark_changed(name)

    @staticmethod
    def _shown(value):
        """A value as its field shows it."""
        return ('default' if value is None else 'on' if value is True else 'off' if value is False
                else json.dumps(value) if isinstance(value, list) else str(value))

    def recommended_value(self, name):
        """What the recommendation says for one field: the model card's value for the mode in use where the card
        covers the field, else the screen's recommended selection (the engine's tested launch, or Dream's default)."""
        mode = (getattr(self, 'modes', None) or {}).get(getattr(self, 'active_mode', None) or '')
        if isinstance(mode, dict) and name in (mode.get('values') or {}):
            return mode['values'][name]
        rec = (self.settings or {}).get('recommended') or {}
        return rec.get(name) if name in ('gpus', 'ctx') else (rec.get('options') or {}).get(name)

    def field_text(self, name):
        field = self.fields[name][0]
        return (field.get_active_text() if isinstance(field, Gtk.ComboBoxText) else field.get_text()) or ''

    def differs(self, name):
        current, wanted = self.field_text(name).strip(), self._shown(self.recommended_value(name))
        if current == wanted:
            return False
        try:
            return float(current) != float(wanted)          # 0.60 and 0.6 are the same setting
        except ValueError:
            return True

    def mark_changed(self, name):
        back = getattr(self, 'back_buttons', {}).get(name)
        if back is None or name not in self.fields:
            return
        if self.differs(name):
            back.set_tooltip_text('Changed from the recommendation ('
                                  + self._shown(self.recommended_value(name)) + '). Click to go back to it.')
            back.show()
        else:
            back.hide()

    def restore_field(self, name):
        field, wanted = self.fields[name][0], self._shown(self.recommended_value(name))
        if isinstance(field, Gtk.ComboBoxText):
            rows = [row[0] for row in field.get_model()]
            if wanted not in rows:
                field.append_text(wanted)
                rows.append(wanted)
            field.set_active(rows.index(wanted))
        else:
            field.set_text(wanted)
        self.mark_changed(name)

    def show_fields(self):
        """The Advanced fields, shown; their column keeps their width with Advanced closed, so the card beside it stays
        where it is."""
        self.advanced.show_all()
        self.fields_column.set_size_request(-1, -1)

    def fill_mode(self):
        self.modes = self.settings.get('modes')
        thinking, effort = self.fields.get('thinking'), self.fields.get('reasoning_effort')
        self.active_mode = None
        if not self.modes or not thinking:
            self.mode_box.hide()        # DREAM-180: no Mode/Effort row; the card says when there is no recommendation
            self.render_card()
            return
        self.mode_effort.remove_all()
        for choice in (effort[1]['choices'] if effort else []):
            self.mode_effort.append_text(choice)
        thinking[0].connect('changed', self.thinking_changed)
        if effort:
            effort[0].connect('changed', lambda f: self.mode_effort.set_active(f.get_active()))
            self.mode_effort.set_active(effort[0].get_active())
        self.mode_box.show_all()
        for widget in (self.mode_label, self.mode_think, self.mode_instruct):
            widget.set_visible(bool(self.modes['instruct']))       # GLM: effort only; its thinking-off is unofficial
        self.mode_instruct.set_label(self.modes['instruct']['label'] if self.modes['instruct'] else 'Instruct')
        self.effort_label.set_visible(bool(effort))
        self.mode_effort.set_visible(bool(effort))
        self.thinking_changed(thinking[0])

    def mirror(self, name, source):
        if name in self.fields and source.get_active() >= 0:
            self.fields[name][0].set_active(source.get_active())

    def mode_toggled(self, button):
        if self.modes and self.modes['instruct'] and 'thinking' in self.fields:
            choices = self.fields['thinking'][0].get_model()
            wanted = 'on' if button.get_active() else 'off'
            self.fields['thinking'][0].set_active(next(i for i, row in enumerate(choices) if row[0] == wanted))

    def thinking_changed(self, field):
        mode = 'instruct' if field.get_active_text() == 'off' and self.modes['instruct'] else 'thinking'
        if self.active_mode and mode != self.active_mode:     # re-seed the sampling rows the user has not edited
            current = {}
            for name in self.modes[mode]['values']:
                try:
                    current[name] = float(self.fields[name][0].get_text())
                except (KeyError, ValueError):
                    pass
            for name, value in refill(current, self.modes[self.active_mode]['values'], self.modes[mode]['values']).items():
                self.fields[name][0].set_text(str(value))
                self.source_labels[name].set_text('Model card (mode switch)')
                self.fields[name][0].set_tooltip_text(self.fields[name][1]['hint'] + '\nModel card (mode switch)')
        if self.active_mode:
            self.source_labels['thinking'].set_text('Mode: ' + (self.modes[mode]['label'] if field.get_active_text() != 'off'
                                                            or mode == 'instruct' else 'thinking off (unofficial)'))
        self.active_mode = mode
        (self.mode_instruct if mode == 'instruct' else self.mode_think).set_active(True)
        self.mode_effort.set_sensitive(field.get_active_text() != 'off')
        self.render_card()

    def lanes_warning(self):
        """DREAM-701: one line, on its own line, when the lanes chosen hold more context in all than the engine's
        tested launch for this model; '' otherwise, and with no tested launch. Every lane after the first keeps its
        whole sub-agent context on the cards, so a load past what was tested can succeed and then run out of card
        memory. Said only: the load goes ahead as chosen."""
        rec, sources = (self.settings or {}).get('recommended') or {}, (self.settings or {}).get('recommended_sources') or {}
        if not all(str(sources.get(name, '')).startswith('Engine: ') for name in ('ctx', 'parallel', 'slot_ctx')):
            return ''
        options = rec.get('options') or {}
        try:
            tested = rec['ctx'] + (options['parallel'] - 1) * options['slot_ctx']
            context, lanes, each = (int(self.field_text(name)) for name in ('ctx', 'parallel', 'slot_ctx'))
        except (KeyError, TypeError, ValueError):
            return ''
        total = context + (lanes - 1) * each
        if not options.get('slot_ctx') or lanes < 2 or each <= 0 or total <= tested:
            return ''
        return (f"\nHeavy on card memory: {lanes} lanes hold {total:,} tokens of context in all "
                f"({context:,} + {lanes - 1} × {each:,}). The tested launch for this model holds {tested:,}. "
                "It will load, and may then run very slowly. Lower Sub-agent context or Parallel requests to stay inside it.")

    def refresh_facts(self):
        if not hasattr(self, 'facts_box') or not self.settings:
            return
        facts = dict(self.settings.get('facts') or {})
        facts.setdefault('context_limit', self.settings.get('context_limit'))
        facts['speculative'] = dict(facts.get('speculative') or {})
        for field_name, key in (('ctx', 'configured_context'), ('spec_k', 'count'), ('speculative', 'enabled')):
            if field_name not in self.fields:
                continue
            field, _ = self.fields[field_name]
            try:
                value = (None if field.get_active_text() == 'default' else field.get_active_text() == 'on') if field_name == 'speculative' else int(field.get_text())
                (facts if field_name == 'ctx' else facts['speculative'])[key] = value
            except ValueError:
                pass
        if 'ctx' in self.fields and 'gpus' in self.fields:
            try:
                context = int(self.fields['ctx'][0].get_text())
                gpu = self.fields['gpus'][0].get_text()
                origin = (self.settings['sources'].get('ctx', '') if context == self.settings['selection']['ctx']
                          else 'Custom context for this launch')
                self.summary.set_text(f"Context {context:,} · GPUs {'auto' if gpu == 'default' else gpu}\n{origin}"
                                      + self.lanes_warning())
            except ValueError:
                pass
        data = recommended_card(self.modes, [], self.active_mode, facts=facts)
        for child in self.facts_box.get_children():
            self.facts_box.remove(child)
        for name, value in data.get('facts', []):
            row = Gtk.Box(spacing=16)
            key = wrapped(name, 'rec-key', 28)
            val = wrapped(str(value), 'rec-fact-value', 30)
            row.pack_start(key, True, True, 0)
            row.pack_start(val, True, True, 0)
            self.facts_box.pack_start(row, False, False, 0)
        self.facts_box.show_all()

    def render_card(self):
        """The Recommended settings card, from protocol.recommended_card: per mode its use and values (the mode in use
        marked), the reasoning efforts, the source, and the load screen's notes."""
        for child in self.card.get_children():
            self.card.remove(child)
        data = recommended_card(self.modes, (self.settings or {}).get('notes'), self.active_mode)
        head = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        head.pack_start(label(data['title'], 'rec-title'), False, False, 0)
        if data['source']:
            head.pack_start(wrapped(data['source'], 'rec-source', 64), False, False, 0)
        self.card.pack_start(head, False, False, 0)
        self.facts_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.card.pack_start(self.facts_box, False, False, 0)
        self.refresh_facts()
        current = next((mode for mode in data['modes'] if mode['active']), None)
        if current:
            self.card.pack_start(wrapped(current['name'] + ' · ' + current['when'], 'rec-when', 60), False, False, 0)
        details = Gtk.Expander(label='Sampling, reasoning & model notes')
        detail_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        details.add(detail_box)
        self.card.pack_start(details, False, False, 0)
        if data['empty']:
            self.card.pack_start(wrapped(data['empty'], 'rec-text'), False, False, 0)
        for mode in data['modes']:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            box.get_style_context().add_class('rec-mode')
            if mode['active']:
                box.get_style_context().add_class('active')
            top = Gtk.Box(spacing=10)
            top.pack_start(label(mode['name'].upper(), 'rec-mode-name'), False, False, 0)
            if mode['active']:
                pill = label('In use', 'rec-pill')
                pill.set_valign(Gtk.Align.CENTER)
                top.pack_start(pill, False, False, 0)
            box.pack_start(top, False, False, 0)
            if mode['when']:
                box.pack_start(wrapped(mode['when'][0].upper() + mode['when'][1:], 'rec-when', 50), False, False, 0)
            values = Gtk.Grid(column_spacing=28, row_spacing=5)
            for row, (name, value) in enumerate(mode['rows']):
                values.attach(label(name, 'rec-key'), 0, row, 1, 1)
                values.attach(wrapped(value, 'rec-value', 26), 1, row, 1, 1)
            box.pack_start(values, False, False, 0)
            if mode['unset']:
                box.pack_start(wrapped('Not on the card, so off: ' + ', '.join(mode['unset']).lower() + '.',
                                       'rec-text', 50), False, False, 0)
            detail_box.pack_start(box, False, False, 0)
        for title, rows in (('Reasoning effort', data['effort']), ('Notes', [['•', note] for note in data['notes']])):
            if not rows:
                continue
            section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            section.pack_start(label(title, 'rec-heading'), False, False, 0)
            grid = Gtk.Grid(column_spacing=12, row_spacing=6)
            for row, (name, text) in enumerate(rows):
                key = label(name, 'rec-level')
                key.set_valign(Gtk.Align.START)
                grid.attach(key, 0, row, 1, 1)
                grid.attach(wrapped(text, 'rec-text', 50), 1, row, 1, 1)
            section.pack_start(grid, False, False, 0)
            detail_box.pack_start(section, False, False, 0)
        self.card.show_all()

    def reset_settings(self, *_):
        if self.settings:
            self.settings['sources'] = self.settings['recommended_sources']
            self.fill_settings(self.settings['recommended'])
            self.fill_mode()
            rec = self.settings['recommended']
            self.summary.set_text(f"Context {rec['ctx']:,} · GPUs {rec['gpus'] or 'auto'}\n" + self.settings['sources']['ctx'])
            self.message.set_text('Recommendations restored. Saved settings change only after a successful load.')
            self.show_fields()

    def launch(self, *_):
        if (self.owner.running and not getattr(self.owner, 'allows_parallel_conversations', False)
                and not getattr(self, 'load_only', False)):
            return
        index = self.engines.get_active()
        if not 0 <= index < len(self.choices):
            return
        request = dict(choice=dict(self.choices[index]), workspace=self.folder.get_filename() or self.owner.cwd,
                       context_self_edit=bool(self.clm_available() and self.clm_toggle.get_active()))
        if not self.load_only:
            # DREAM-827: the numbers this screen does not show are the ones saved in Settings, not fixed ones here.
            saved = self.saved_clm()
            request['context_management'] = {
                'mode': (self.clm_manager.get_active_id() or 'self') if request['context_self_edit'] else 'off',
                'schedule': self.clm_schedule.get_active_id() or 'auto',
                'rewrite_at': saved['context_rewrite_at'], 'rewrite_tokens': saved['context_rewrite_tokens'],
                'target': saved['context_target'], 'companion_model': saved['context_companion_model'],
            }
            request['bots_context_self_edit'] = bool(self.bots_clm_toggle.get_active())
        try:
            if request['choice']['kind'] == 'provider':
                if not self.provider_model_valid():
                    self.message.set_text('Choose a model from the list, and a supported effort or Provider default.')
                    return
                request['choice']['model'] = self.main_model.get_text().strip() or None
                if self.limit_snapshot is None:
                    self.message.set_text('Wait for the conversation limits to finish checking.')
                    return
                request['limits'] = dict(self.limit_values)
                request['limits_preview'] = self.limit_snapshot
            request['effort'] = self.main_effort.get_active_id() or None
            if request['choice']['kind'] == 'local':
                if self.settings is None:
                    self.message.set_text('Wait for model settings before starting.')
                    return
                selection = {'options': {}}
                for name, (field, control) in self.fields.items():
                    raw = field.get_active_text() if isinstance(field, Gtk.ComboBoxText) else field.get_text().strip()
                    try:
                        value = (control.get('default') if raw == 'default' else raw == 'on' if control['kind'] == 'bool'
                                 else int(raw) if control['kind'] == 'int' else float(raw) if control['kind'] == 'float'
                                 else json.loads(raw) if control['kind'] == 'stop' else raw)
                    except (ValueError, TypeError):
                        title = FIELD_LABELS.get(name, name.replace('_', ' ').title())
                        expected = {'int': 'a whole number', 'float': 'a number',
                                    'stop': 'a list of stop sequences, such as ["END"]'}.get(control['kind'], 'a valid value')
                        self.advanced.set_expanded(True)
                        field.grab_focus()
                        raise ValueError(f'Enter {expected} for {title}.') from None
                    (selection if name in ('ctx', 'gpus') else selection['options'])[name] = value
                request.update(selection=selection, identity=self.settings['identity'], revision=self.settings['revision'])
            if getattr(self, 'load_only', False):
                if request['choice']['kind'] == 'local':
                    if self.owner.running:
                        self.owner.load_model(request)
                    else:
                        self.owner.launch_selection(request)
                return
            self.owner.launch_selection(request)
        except (ValueError, TypeError) as exc:
            self.message.set_text(f'Check the advanced settings: {exc}')

    def set_running(self, running):
        self.launching = bool(running)
        index = self.engines.get_active()
        ready = 0 <= index < len(self.choices) and self.choices[index].get('ready') is True
        self.start.set_sensitive(not running and ready)
        self.cancel.set_sensitive(not running)
        self.engines.set_sensitive(not running)
        self.refresh.set_sensitive(not running)
        self.browse_file.set_sensitive(not running)
        self.browse_folder.set_sensitive(not running)
        self.folder.set_sensitive(not running)
        self.advanced.set_sensitive(not running)
        self.mode_box.set_sensitive(not running)
        self.accounts.set_sensitive(not running)
        self.limit_box.set_sensitive(not running)
        self.clm_box.set_sensitive(not running)
        index = self.engines.get_active()
        self.provider_model_select.set_sensitive(not running and 0 <= index < len(self.choices)
                                                 and self.choices[index]['kind'] == 'provider')
        main = self.choices[index] if 0 <= index < len(self.choices) else {}
        metadata = next((c for c in self.provider_choices if c['key'] == main.get('provider')), {})
        self.main_effort.set_sensitive(not running and main.get('kind') == 'provider'
                                       and bool(metadata.get('efforts') or self.main_effort.get_active_id()))
        self.reset.set_sensitive(not running)
        self.spinner.start() if running else self.spinner.stop()
