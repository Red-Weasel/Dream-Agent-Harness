"""Run desktop setup against a retained home, preserving unrelated preferences."""
from configparser import ConfigParser
import importlib.util
import os
from pathlib import Path
import subprocess


IMAGE = Path(__file__).parents[1] / 'dream/bots/computer_image'


def test_retained_home_replaces_wallpaper_overrides_without_losing_settings(tmp_path):
    spec = importlib.util.spec_from_file_location('desktop_setup', IMAGE / 'setup-desktop.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (tmp_path / '.fluxbox').mkdir()
    init = tmp_path / '.fluxbox/init'
    init.write_text('session.styleFile: /old/theme\nsession.styleOverlay: /old/overlay\n'
                    'session.screen0.rootCommand: fbsetbg /missing/wallpaper.jpg\n'
                    'session.screen0.workspaces: 4\n')
    menu = tmp_path / '.fluxbox/menu'
    menu.write_text('[begin] (My menu)\n  [exec] (Notes) {xterm -e nano}\n'
                    '  [exec] (Browser) {/opt/dream-computer/launch-browser.sh}\n[end]\n')
    apps = tmp_path / '.fluxbox/apps'
    custom_rule = ('[app] (class=XTerm)\n  [Dimensions] {800 500}\n[end]\n'
                   '[app] (class=Brave-browser)\n  [Workspace] {2}\n'
                   '  [Deco] {NONE}\n[end]\n'
                   '[app] (class=firefox-esr)\n  [Workspace] {3}\n[end]\n')
    apps.write_text(custom_rule)
    desktop = tmp_path / '.config/pcmanfm/dream/desktop-items-0.conf'
    desktop.parent.mkdir(parents=True)
    desktop.write_text('[*]\nwallpaper_mode=color\nsort=mtime;ascending;\n'
                       '[My document.txt]\nx=91\ny=72\n')
    (tmp_path / '.gtkrc-2.0').write_text('gtk-font-name="Sans 8"\ngtk-double-click-time=350\n')
    module.configure(tmp_path, IMAGE)
    first = init.read_text()
    first_apps = apps.read_text()
    module.configure(tmp_path, IMAGE)
    assert init.read_text() == first
    assert apps.read_text() == first_apps
    # DREAM-732: Dream's maximize rules lead the file (Fluxbox uses the first
    # match); the owner's own rules follow them exactly as written.
    assert first_apps.endswith(custom_rule), 'Other rules must not be rewritten'
    dream_rules = first_apps[:-len(custom_rule)]
    assert dream_rules == ''.join(rule + '\n  [Maximized]\t{yes}\n[end]\n'
                                  for rule in module.BROWSER_RULES)
    assert '/old/' not in first and 'fbsetbg' not in first
    assert 'session.screen0.rootCommand: true' in first
    assert 'session.screen0.workspaces: 4' in first
    assert '[exec] (Notes) {xterm -e nano}' in menu.read_text()
    assert menu.read_text().count('[exec] (Firefox)') == 1
    assert '[exec] (Browser)' not in menu.read_text()
    config = ConfigParser()
    config.read(desktop)
    assert config['*']['wallpaper_mode'] == 'fit'
    assert Path(config['*']['wallpaper']).is_file()
    assert config['*']['sort'] == 'mtime;ascending;'
    assert config['My document.txt']['x'] == '91'
    assert 'gtk-double-click-time=350' in (tmp_path / '.gtkrc-2.0').read_text()


def test_firefox_launcher_uses_separate_persistent_profile(tmp_path):
    binary = tmp_path / 'firefox-esr'
    binary.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    binary.chmod(0o700)
    result = subprocess.run(['bash', str(IMAGE / 'launch-firefox.sh')],
                            env={**os.environ, 'HOME': str(tmp_path),
                                 'PATH': str(tmp_path) + ':' + os.environ['PATH']},
                            capture_output=True, text=True, check=True)
    assert result.stdout.splitlines() == ['--profile', str(tmp_path / '.firefox-profile'), 'about:blank']
    assert (tmp_path / '.firefox-profile').is_dir()
