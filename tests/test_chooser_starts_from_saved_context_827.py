"""DREAM-827: the start screen's Ctx Rewrite box starts from the switch saved in Settings.

The owner, 2026-12-01: Settings showed "Ctx Rewrite: enabled by default" with its switch off, and he feared it was
wired backwards. It was not: the row's name read as a statement, and the start screen ignored the switch altogether
(its box started unticked at every launch, and its launch carried fixed rewrite numbers instead of the saved ones)."""
import importlib.util
import sys
import types

import pytest

from dream.core import profiles, settings
from dream.gui import settings_panel


class Widget:
    """Stands in for a GTK widget: remembers what it was set to."""
    def __init__(self):
        self.active = self.sensitive = self.active_id = self.text = None

    def set_active(self, value): self.active = value
    def get_active(self): return self.active
    def set_sensitive(self, value): self.sensitive = value
    def set_active_id(self, value): self.active_id = value
    def get_active_id(self): return self.active_id
    def set_text(self, value): self.text = value
    def get_accessible(self): return types.SimpleNamespace(set_description=lambda text: None)


@pytest.fixture
def chooser(tmp_path, monkeypatch):
    """The chooser's own logic with GTK replaced (as tests/test_council_startup.py loads it): no display opens."""
    monkeypatch.setattr(profiles, 'settings_path', lambda: tmp_path / 'runtime-settings.json')
    from pathlib import Path
    from dream.desktop import startup
    gi = types.ModuleType('gi.repository')
    gi.Gtk = types.SimpleNamespace(Box=object, ComboBoxText=type('ComboBoxText', (), {}))
    gi.GLib = gi.Pango = types.SimpleNamespace()
    browser = types.ModuleType('dream.desktop.browser')
    browser.label = lambda *args: None
    monkeypatch.setitem(sys.modules, 'gi', types.ModuleType('gi'))
    monkeypatch.setitem(sys.modules, 'gi.repository', gi)
    monkeypatch.setitem(sys.modules, 'dream.desktop.browser', browser)
    spec = importlib.util.spec_from_file_location('dream.desktop._onboarding_fixture_827',
                                                  Path(startup.__file__).with_name('onboarding.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    made = module.Onboarding.__new__(module.Onboarding)
    for name in ('clm_toggle', 'clm_options', 'clm_manager', 'clm_schedule', 'clm_note', 'bots_clm_toggle',
                 'bots_clm_note'):
        setattr(made, name, Widget())
    made.load_only, made.choices, made.engines = False, [{}], types.SimpleNamespace(get_active=lambda: 0)
    made.clm_available = lambda: True
    return made


def test_the_box_starts_off_when_nothing_is_saved(chooser):
    chooser.reset_clm()
    assert chooser.clm_toggle.active is False and chooser.clm_options.sensitive is False
    assert (chooser.clm_manager.active_id, chooser.clm_schedule.active_id) == ('self', 'auto')


def test_the_box_starts_on_with_the_saved_manager_and_schedule(chooser):
    settings.set_value('behaviour.context_self_edit', 'on')
    settings.set_value('behaviour.context_schedule', 'turn')
    chooser.reset_clm()
    assert chooser.clm_toggle.active is True and chooser.clm_options.sensitive is True
    assert (chooser.clm_manager.active_id, chooser.clm_schedule.active_id) == ('self', 'turn')


def test_an_agent_that_cannot_rewrite_and_a_load_only_screen_stay_off(chooser):
    settings.set_value('behaviour.context_self_edit', 'on')
    chooser.clm_available = lambda: False
    chooser.reset_clm()
    assert chooser.clm_toggle.active is False and chooser.clm_toggle.sensitive is False
    chooser.clm_available = lambda: True
    chooser.load_only = True
    chooser.reset_clm()
    assert chooser.clm_toggle.active is False


def test_the_saved_numbers_are_the_ones_a_launch_carries(chooser):
    assert chooser.saved_clm()['context_rewrite_tokens'] == 64000
    settings.set_value('behaviour.context_rewrite_tokens', '1000000')
    saved = chooser.saved_clm()
    assert saved['context_rewrite_tokens'] == 1_000_000 and saved['context_rewrite_at'] == 50
    import inspect
    source = inspect.getsource(type(chooser).launch)
    assert "'rewrite_tokens': saved['context_rewrite_tokens']" in source and "'rewrite_tokens': 64000" not in source


def test_the_settings_row_is_named_for_what_the_switch_does():
    labels = next(v for v in vars(settings_panel).values()
                  if isinstance(v, dict) and 'behaviour.context_self_edit' in v
                  and isinstance(v['behaviour.context_self_edit'], tuple))
    title, help_text = labels['behaviour.context_self_edit']
    assert title == 'Ctx Rewrite: on for new conversations' and 'enabled by default' not in title + help_text
    assert "start screen" in help_text
