#!/bin/bash
set -euo pipefail
umask 077
mkdir -p "$HOME/.fluxbox" "$HOME/.config/pcmanfm/dream" "$HOME/Desktop"
python3 /opt/dream-computer/setup-desktop.py
browser_name=Brave
browser_icon=brave-browser
if [[ "${DREAM_COMPUTER_BROWSER:-brave}" == chromium ]]; then
    browser_name=Chromium
    browser_icon=chromium
fi
# Fluxbox's root menu is also available from the empty desktop's right click.
# Remove only the exact legacy launcher owned by Dream, preserving user shortcuts.
if [[ -f "$HOME/Desktop/Browser.desktop" ]] && grep -qx 'Exec=/opt/dream-computer/launch-browser.sh' "$HOME/Desktop/Browser.desktop"; then
    rm "$HOME/Desktop/Browser.desktop"
fi
cat > "$HOME/Desktop/$browser_name.desktop" <<BROWSER
[Desktop Entry]
Type=Application
Name=$browser_name
Icon=$browser_icon
Exec=/opt/dream-computer/launch-browser.sh
Terminal=false
BROWSER
cat > "$HOME/Desktop/Firefox.desktop" <<'FIREFOX'
[Desktop Entry]
Type=Application
Name=Firefox
Icon=firefox-esr
Exec=/opt/dream-computer/launch-firefox.sh
Terminal=false
FIREFOX
cat > "$HOME/Desktop/Terminal.desktop" <<'TERMINAL'
[Desktop Entry]
Type=Application
Name=Terminal
Icon=utilities-terminal
Exec=xterm
Terminal=false
TERMINAL
cat > "$HOME/Desktop/Files.desktop" <<'FILES'
[Desktop Entry]
Type=Application
Name=Files
Icon=system-file-manager
Exec=pcmanfm /home/dream/work
Terminal=false
FILES
chmod 700 "$HOME/Desktop/$browser_name.desktop" "$HOME/Desktop/Firefox.desktop" "$HOME/Desktop/Terminal.desktop" "$HOME/Desktop/Files.desktop"
