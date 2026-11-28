"""DREAM-734: file pickers fit the bot computer's screen; the sandbox banner is hidden by policy."""
from configparser import ConfigParser
import importlib.util
import json
from pathlib import Path
import re

import pytest


IMAGE = Path(__file__).parents[1] / 'dream/bots/computer_image'
SETTINGS = '.config/glib-2.0/settings/keyfile'
CHOOSER = 'org/gtk/settings/file-chooser'


@pytest.fixture
def desktop(tmp_path):
    spec = importlib.util.spec_from_file_location('desktop_setup_734', IMAGE / 'setup-desktop.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.FLUXBOX_DEFAULT_APPS = tmp_path / 'no-system-default'
    return module


def chooser(home):
    config = ConfigParser(interpolation=None)
    config.optionxform = str
    config.read(home / SETTINGS)
    return dict(config[CHOOSER])


def test_new_home_gets_a_file_picker_size_inside_the_work_area(desktop, tmp_path):
    desktop.configure(tmp_path, IMAGE)
    # GTK ignores a saved size unless a position (not negative) is saved with it.
    assert chooser(tmp_path) == {'window-size': '(900, 560)', 'window-position': '(0, 0)'}
    first = (tmp_path / SETTINGS).read_text()
    desktop.configure(tmp_path, IMAGE)
    assert (tmp_path / SETTINGS).read_text() == first


@pytest.mark.parametrize('saved', ['(1203, 924)', '(900, 700)', '(-1, -1)', 'broken'])
def test_retained_home_with_an_oversized_picker_is_repaired_and_keeps_other_settings(desktop, tmp_path, saved):
    settings = tmp_path / SETTINGS
    settings.parent.mkdir(parents=True)
    # What GTK itself saved after the 1203x924 picker was closed once.
    settings.write_text(f'[{CHOOSER}]\nwindow-size={saved}\nwindow-position=(0, 0)\n'
                        "show-hidden=true\nsort-column='modified'\n\n[org/gtk/settings/color-chooser]\n"
                        "selected-color=(true, 1.0, 0.0, 0.0, 1.0)\n")
    desktop.configure(tmp_path, IMAGE)
    assert chooser(tmp_path) == {'window-size': '(900, 560)', 'window-position': '(0, 0)',
                                 'show-hidden': 'true', 'sort-column': "'modified'"}
    assert 'selected-color=(true, 1.0, 0.0, 0.0, 1.0)' in settings.read_text()


def test_size_the_owner_chose_that_fits_is_left_alone(desktop, tmp_path):
    settings = tmp_path / SETTINGS
    settings.parent.mkdir(parents=True)
    text = f'# kept\n[{CHOOSER}]\nwindow-size=(1000, 640)\nwindow-position=(26, 23)\n'
    settings.write_text(text)
    desktop.configure(tmp_path, IMAGE)
    assert settings.read_text() == text


def test_damaged_settings_file_is_replaced_instead_of_stopping_startup(desktop, tmp_path):
    settings = tmp_path / SETTINGS
    settings.parent.mkdir(parents=True)
    settings.write_text('window-size=(1203, 924)\nno section above\n')
    desktop.configure(tmp_path, IMAGE)
    assert chooser(tmp_path) == {'window-size': '(900, 560)', 'window-position': '(0, 0)'}


def test_fitting_size_without_a_position_gets_one_so_gtk_uses_it(desktop, tmp_path):
    settings = tmp_path / SETTINGS
    settings.parent.mkdir(parents=True)
    settings.write_text(f'[{CHOOSER}]\nwindow-size=(800, 500)\nwindow-position=(-1, -1)\n')
    desktop.configure(tmp_path, IMAGE)
    assert chooser(tmp_path) == {'window-size': '(800, 500)', 'window-position': '(0, 0)'}


def test_default_picker_size_fits_the_screen_with_the_toolbar_and_a_title_bar(desktop):
    screen = re.search(r'-screen 0 (\d+)x(\d+)x24', (IMAGE / 'start.sh').read_text())
    width, height = desktop.FILE_CHOOSER_SIZE
    limit_width, limit_height = desktop.FILE_CHOOSER_LIMIT
    assert width <= limit_width < int(screen[1])
    # 38 px toolbar and a 31 px title bar were measured on the real desktop.
    assert height <= limit_height <= int(screen[2]) - 38 - 31


def test_every_desktop_program_uses_the_settings_file_setup_writes():
    start = (IMAGE / 'start.sh').read_text()
    # Before the session bus: the file-picker service is started by that bus.
    assert start.index('export GSETTINGS_BACKEND=keyfile\n') < start.index('dbus-launch')


def test_sandbox_banner_is_hidden_by_managed_policy_not_by_changing_launch_flags():
    dockerfile = (IMAGE / 'Dockerfile').read_text()
    policies = {path: json.loads(text) for text, path in re.findall(
        r"printf '%s\\n' '(\{[^']*\})' \\\n\s*> (/etc/\S+)", dockerfile)}
    assert policies == {
        '/etc/brave/policies/managed/dream-computer.json':
            {'CommandLineFlagSecurityWarningsEnabled': False, 'BraveP3AEnabled': False},
        '/etc/chromium/policies/managed/dream-computer.json':
            {'CommandLineFlagSecurityWarningsEnabled': False},
    }
    # Written while the build still runs as root, so the desktop user cannot edit it.
    assert dockerfile.index('/etc/brave/policies/managed') < dockerfile.index('USER 1000:1000')
    launcher = (IMAGE / 'launch-browser.sh').read_text()
    assert '--no-sandbox' in launcher
    assert not re.search(r'--(test-type|disable-infobars)', launcher)
