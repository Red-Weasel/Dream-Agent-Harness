"""Refresh Dream-owned desktop appearance without replacing saved user settings."""
from configparser import ConfigParser, Error as SettingsError
from pathlib import Path
import re
import os

# GTK sizes a file picker from the font: 1200x900 here, on an 800 px tall screen,
# and Fluxbox does not shrink a dialog to fit. GTK uses a saved size instead, but
# only together with a saved position, and it saves both again when a picker is
# closed. start.sh selects the keyfile settings backend so this file is the store.
GTK_SETTINGS = '.config/glib-2.0/settings/keyfile'
FILE_CHOOSER = 'org/gtk/settings/file-chooser'
FILE_CHOOSER_SIZE = (900, 560)
FILE_CHOOSER_LIMIT = (1200, 680)  # Inside the 1280x762 work area, title bar included.
# Fluxbox copies this file into a home that has no apps file of its own.
FLUXBOX_DEFAULT_APPS = Path('/etc/X11/fluxbox/apps')
# Brave, Chromium and Firefox give their ordinary windows the role "browser".
# Their pop-ups, and the file and permission dialogs, have another role or class.
BROWSER_RULES = ('[app] (class=Brave-browser) (role=browser)',
                 '[app] (class=Chromium) (role=browser)',
                 '[app] (class=firefox-esr) (role=browser)')


def browser_rules(text: str) -> str:
    """Put Dream's maximize rules first in a Fluxbox apps file.

    Fluxbox applies only the first [app] group that matches a new window, and
    applies it once, as the window appears: restoring or resizing it afterwards
    is not undone. Lines outside Dream's own groups are returned as written.
    """
    def key(line: str) -> str:
        return ' '.join(line.split())
    owned: dict[str, list[str]] = {key(rule): [] for rule in BROWSER_RULES}
    kept, group = [], None
    for line in text.splitlines():
        if group is not None and key(line).lower().startswith(('[app]', '[group]', '[startup]')):
            group = None  # A Dream group left without [end] stops at the next group.
        if group is None:
            if key(line) in owned:
                group = owned[key(line)]
            else:
                kept.append(line)
        elif key(line).lower() == '[end]':
            group = None
        elif not key(line).lower().startswith('[maximized]'):
            group.append(line)  # Anything else Fluxbox was asked to remember for it.
    block = ''.join(rule + '\n' + ''.join(line + '\n' for line in owned[key(rule)])
                    + '  [Maximized]\t{yes}\n[end]\n' for rule in BROWSER_RULES)
    return block + ''.join(line + '\n' for line in kept)


def configure(home: Path, assets: Path) -> None:
    fluxbox = home / '.fluxbox'
    fluxbox.mkdir(parents=True, exist_ok=True)
    init = fluxbox / 'init'
    text = init.read_text() if init.exists() else ''
    # An old overlay/rootCommand can override styleFile and launch fbsetbg's
    # missing Debian wallpaper even after the image theme has been corrected.
    text = re.sub(r'^session(?:\.screen\d+)?\.(?:styleFile|styleOverlay|rootCommand):.*\n?', '', text,
                  flags=re.MULTILINE)
    init.write_text(text.rstrip() + '\n' +
                    f'session.styleFile: {assets / "desktop.style"}\n'
                    f'session.styleOverlay: {assets / "desktop.style"}\n'
                    'session.screen0.rootCommand: true\n')

    menu = fluxbox / 'menu'
    text = menu.read_text() if menu.exists() else '[begin] (Dream computer)\n[end]\n'
    # Keep custom menu entries, replacing only Dream's own launch commands.
    text = re.sub(r'^[ \t]*\[exec\].*\{(?:/opt/dream-computer/launch-(?:browser|firefox)\.sh|xterm|pcmanfm /home/dream/work)\}[ \t]*\n?',
                  '', text, flags=re.MULTILINE)
    browser = 'Chromium' if os.environ.get('DREAM_COMPUTER_BROWSER') == 'chromium' else 'Brave'
    entries = (f'  [exec] ({browser}) {{/opt/dream-computer/launch-browser.sh}}\n'
               '  [exec] (Firefox) {/opt/dream-computer/launch-firefox.sh}\n'
               '  [exec] (Terminal) {xterm}\n'
               '  [exec] (Files) {pcmanfm /home/dream/work}\n')
    text = re.sub(r'(^\[begin\].*\n)', lambda match: match[1] + entries,
                  text, count=1, flags=re.MULTILINE)
    menu.write_text(text)

    # Every normal browser window fills the screen above the toolbar, whoever
    # opened it: the launcher, Ctrl+N, a page, CDP or a restored session.
    apps = fluxbox / 'apps'
    source = apps if apps.exists() else FLUXBOX_DEFAULT_APPS
    apps.write_text(browser_rules(source.read_text() if source.exists() else ''))

    def update(relative: str, section: str, values: dict[str, str]) -> None:
        path = home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        config = ConfigParser(interpolation=None, strict=False)
        config.optionxform = str
        if path.exists():
            config.read(path)
        if not config.has_section(section):
            config.add_section(section)
        for key, value in values.items():
            config.set(section, key, value)
        with path.open('w') as stream:
            config.write(stream, space_around_delimiters=False)

    update('.config/pcmanfm/dream/desktop-items-0.conf', '*', {
        'wallpaper_mode': 'fit', 'wallpaper_common': '1',
        'wallpaper': str(assets / 'wallpaper.jpg'), 'desktop_bg': '#0b0d13',
        'desktop_fg': '#f5f2f8', 'desktop_shadow': '#000000',
        'desktop_font': 'DejaVu Sans 11', 'show_wm_menu': '1',
        'show_documents': '0', 'show_trash': '0', 'show_mounts': '0',
    })
    update('.config/gtk-3.0/settings.ini', 'Settings', {
        'gtk-theme-name': 'Adwaita-dark', 'gtk-icon-theme-name': 'Adwaita',
        'gtk-font-name': 'DejaVu Sans 11', 'gtk-application-prefer-dark-theme': '1',
    })
    # A size the owner chose is kept while it fits; a missing or oversized one
    # (the default GTK saved from an earlier picker) is replaced.
    saved = ConfigParser(interpolation=None, strict=False)
    saved.optionxform = str
    try:
        saved.read(home / GTK_SETTINGS)
    except SettingsError:
        # GLib cannot read such a file either; a damaged one must not stop startup.
        (home / GTK_SETTINGS).unlink()
        saved = ConfigParser()
    size =re.fullmatch(r'\((\d+), ?(\d+)\)', saved.get(FILE_CHOOSER, 'window-size', fallback=''))
    place = re.fullmatch(r'\(\d+, ?\d+\)', saved.get(FILE_CHOOSER, 'window-position', fallback=''))
    chooser = {}
    if not size or int(size[1]) > FILE_CHOOSER_LIMIT[0] or int(size[2]) > FILE_CHOOSER_LIMIT[1]:
        chooser['window-size'] = '(%d, %d)' % FILE_CHOOSER_SIZE
    if not place:
        chooser['window-position'] = '(0, 0)'
    if chooser:
        update(GTK_SETTINGS, FILE_CHOOSER, chooser)
    gtk2 = home / '.gtkrc-2.0'
    text = gtk2.read_text() if gtk2.exists() else ''
    text = re.sub(r'^gtk-(?:theme-name|icon-theme-name|font-name)\s*=.*\n?', '', text,
                  flags=re.MULTILINE)
    gtk2.write_text(text.rstrip() + '\n' +
                    'gtk-theme-name="Adwaita-dark"\n'
                    'gtk-icon-theme-name="Adwaita"\n'
                    'gtk-font-name="DejaVu Sans 11"\n')


if __name__ == '__main__':
    configure(Path.home(), Path(__file__).resolve().parent)
