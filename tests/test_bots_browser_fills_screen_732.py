"""DREAM-732: every normal browser window on a bot computer opens maximized."""
import importlib.util
from pathlib import Path
import re

import pytest


IMAGE = Path(__file__).parents[1] / 'dream/bots/computer_image'
MAXIMIZED = '  [Maximized]\t{yes}\n[end]\n'
# What a new home receives from Fluxbox 1.3.5 before Dream's rules are added.
FLUXBOX_DEFAULT = '[app] (name=fbrun)\n  [Position]\t(WINCENTER)\t{0 0}\n  [Layer]\t{2}\n[end]\n\n'


@pytest.fixture
def desktop(tmp_path):
    spec = importlib.util.spec_from_file_location('desktop_setup_732', IMAGE / 'setup-desktop.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # The test machine may have Fluxbox installed; the image's copy is modelled below.
    module.FLUXBOX_DEFAULT_APPS = tmp_path / 'no-system-default'
    return module


def dream_block(desktop):
    return ''.join(rule + '\n' + MAXIMIZED for rule in desktop.BROWSER_RULES)


def test_rules_match_only_normal_windows_of_each_browser(desktop):
    # Window class as each browser sets it, and the role of an ordinary window.
    # No rule may match by class alone: pop-ups and dialogs share the class.
    assert desktop.BROWSER_RULES == (
        '[app] (class=Brave-browser) (role=browser)',
        '[app] (class=Chromium) (role=browser)',
        '[app] (class=firefox-esr) (role=browser)',
    )


@pytest.mark.parametrize('existing', ['', FLUXBOX_DEFAULT, '[app] (class=XTerm)\n  [Maximized]\t{no}\n[end]'])
def test_new_and_retained_homes_get_rules_first_and_only_once(desktop, tmp_path, existing):
    apps = tmp_path / '.fluxbox/apps'
    if existing:
        apps.parent.mkdir()
        apps.write_text(existing)
    desktop.configure(tmp_path, IMAGE)
    first = apps.read_text()
    kept = existing if existing.endswith('\n') or not existing else existing + '\n'
    assert first == dream_block(desktop) + kept
    desktop.configure(tmp_path, IMAGE)  # The next container start changes nothing.
    assert apps.read_text() == first


def test_new_home_keeps_the_rules_fluxbox_would_have_copied_into_it(desktop, tmp_path):
    desktop.FLUXBOX_DEFAULT_APPS = tmp_path / 'system-apps'
    desktop.FLUXBOX_DEFAULT_APPS.write_text(FLUXBOX_DEFAULT)
    home = tmp_path / 'home'
    desktop.configure(home, IMAGE)
    assert (home / '.fluxbox/apps').read_text() == dream_block(desktop) + FLUXBOX_DEFAULT


def test_rule_fluxbox_rewrote_is_recognised_and_turned_back_on(desktop):
    # Fluxbox rewrites the file when something is remembered through its window
    # menu: other spacing, extra settings, and possibly Maximized turned off.
    rewritten = ('[app] (name=fbrun)\n  [Layer]\t{2}\n[end]\n'
                 '[app]  (class=Brave-browser)\t(role=browser)\n'
                 '  [Workspace]\t{1}\n  [Maximized]\t{no}\n[end]\n'
                 '[app] (class=Brave-browser) (role=pop-up)\n  [Layer]\t{2}\n[end]\n')
    result = desktop.browser_rules(rewritten)
    assert result == (
        '[app] (class=Brave-browser) (role=browser)\n  [Workspace]\t{1}\n' + MAXIMIZED
        + '[app] (class=Chromium) (role=browser)\n' + MAXIMIZED
        + '[app] (class=firefox-esr) (role=browser)\n' + MAXIMIZED
        + '[app] (name=fbrun)\n  [Layer]\t{2}\n[end]\n'
        '[app] (class=Brave-browser) (role=pop-up)\n  [Layer]\t{2}\n[end]\n')
    assert desktop.browser_rules(result) == result


def test_unfinished_dream_group_does_not_swallow_the_next_rule(desktop):
    damaged = ('[app] (class=Chromium) (role=browser)\n  [Maximized]\t{yes}\n'
               '[app] (class=XTerm)\n  [Dimensions]\t{800 500}\n[end]\n')
    assert desktop.browser_rules(damaged) == (
        dream_block(desktop) + '[app] (class=XTerm)\n  [Dimensions]\t{800 500}\n[end]\n')


def test_launch_size_leaves_pop_ups_smaller_than_the_screen_and_is_not_a_kiosk():
    # Chromium gives --window-size to every window it opens. Normal windows are
    # maximized by the rules above; a pop-up at the full screen size loses its
    # title bar and close button off the top edge.
    launcher = (IMAGE / 'launch-browser.sh').read_text()
    screen = re.search(r'-screen 0 (\d+)x(\d+)x24', (IMAGE / 'start.sh').read_text())
    size = re.search(r'--window-size=(\d+),(\d+) --start-maximized', launcher)
    assert int(size[1]) < int(screen[1]) and int(size[2]) < int(screen[2])
    assert not re.search(r'--(kiosk|start-fullscreen|app=)', launcher)
