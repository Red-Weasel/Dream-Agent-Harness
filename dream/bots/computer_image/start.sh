#!/bin/bash
set -euo pipefail
umask 077
# Browser choice is image configuration, never a shell command supplied by a bot.
case "${DREAM_COMPUTER_BROWSER:-brave}" in
    chromium) browser_command=chromium; browser_profile="$HOME/.browser-profile" ;;
    brave) browser_command=brave-browser; browser_profile="$HOME/.brave-profile" ;;
    *) echo 'Unsupported computer browser' >&2; exit 64 ;;
esac
case "${DREAM_COMPUTER_PROTECTED:-0}" in
    1) browser_profile="$HOME/.protected-browser-profile" ;;
    0) ;;
    *) echo 'Invalid protected computer mode' >&2; exit 64 ;;
esac
pids=()
finish() {
    trap - TERM INT EXIT
    # Let Chromium flush its persistent profile before terminating X.
    # SIGTERM alone can exit before Chromium's deferred cookie write commits.
    timeout 3 python3 - <<'PY' || true
import sys
sys.path.insert(0, '/opt/dream-computer')
from page_browser import CdpClient, discover_ws_url
try:
    client = CdpClient(discover_ws_url(9222))
    client.connect()
    try:
        client.call('Browser.close', {})
    finally:
        client.close()
except Exception:
    pass
PY
    for _ in $(seq 1 40); do
        [[ -z "${browser_pid:-}" ]] || ! kill -0 "$browser_pid" 2>/dev/null && break
        sleep .1
    done
    [[ -n "${browser_pid:-}" ]] && kill -TERM "$browser_pid" 2>/dev/null || true
    for pid in "${pids[@]}"; do kill -TERM "$pid" 2>/dev/null || true; done
    wait || true
}
trap finish TERM INT EXIT
mkdir -p "$HOME/work" /tmp/runtime-dream
if [[ "${DREAM_COMPUTER_PROTECTED:-0}" != 1 ]]; then
    mkdir -p "$browser_profile"
fi
chmod 700 /tmp/runtime-dream
export XDG_RUNTIME_DIR=/tmp/runtime-dream
# The container hostname is stable; stale Chromium singleton files survive crashes.
# There is only one browser process in this container, and it has not started yet.
rm -f "$browser_profile/SingletonLock" "$browser_profile/SingletonCookie" "$browser_profile/SingletonSocket"
Xvfb :1 -screen 0 1280x800x24 -nolisten tcp -ac &
pids+=("$!")
for _ in $(seq 1 100); do xdpyinfo >/dev/null 2>&1 && break; sleep .1; done
xdpyinfo >/dev/null 2>&1
# Initial browser fitting belongs to Fluxbox. Wait until it owns the screen and
# publishes a usable work area instead of racing its new-window startup rules.
window_manager_ready() {
    local root owner check area
    root=$(xprop -root _NET_SUPPORTING_WM_CHECK 2>/dev/null) || return 1
    [[ "$root" =~ window\ id\ \#\ (0x[[:xdigit:]]+) ]] || return 1
    owner=${BASH_REMATCH[1]}
    [[ "$owner" != 0x0 ]] || return 1
    check=$(xprop -id "$owner" _NET_SUPPORTING_WM_CHECK 2>/dev/null) || return 1
    [[ "$check" =~ window\ id\ \#\ (0x[[:xdigit:]]+) ]] || return 1
    [[ "${BASH_REMATCH[1]}" == "$owner" ]] || return 1
    area=$(xprop -root _NET_WORKAREA 2>/dev/null) || return 1
    [[ "$area" =~ =\ [0-9]+,\ [0-9]+,\ ([0-9]+),\ ([0-9]+) ]] || return 1
    (( BASH_REMATCH[1] > 0 && BASH_REMATCH[2] > 0 ))
}
# dbus-run-session keeps the desktop and browser on the same private session bus.
exec_session() {
    /opt/dream-computer/setup-desktop.sh
    fluxbox >/tmp/fluxbox.log 2>&1 & wm_pid=$!; pids+=("$wm_pid")
    for _ in $(seq 1 100); do
        window_manager_ready && break
        kill -0 "$wm_pid" 2>/dev/null || break
        sleep .1
    done
    if ! window_manager_ready; then
        echo 'Computer window manager did not become ready; browser was not started.' >&2
        return 1
    fi
    x11vnc -display :1 -localhost -rfbport 5900 -nopw -forever -shared -viewonly >/tmp/vnc-view.log 2>&1 & pids+=("$!")
    x11vnc -display :1 -localhost -rfbport 5901 -nopw -forever -shared >/tmp/vnc-control.log 2>&1 & pids+=("$!")
    pcmanfm --desktop --profile=dream >/tmp/desktop.log 2>&1 & pids+=("$!")
    # Docker is the outer sandbox; Chromium's setuid sandbox is incompatible with
    # cap-drop/no-new-privileges. No host credentials, sockets or display are mounted.
    /opt/dream-computer/launch-browser.sh >/tmp/browser.log 2>&1 &
    browser_pid=$!
    # Browser windows are user-closeable. Only desktop services govern lifetime.
    python3 /opt/dream-computer/gateway.py & pids+=("$!")
    wait -n "${pids[@]}"
}
# GTK settings live in ~/.config/glib-2.0/settings/keyfile, which desktop setup
# can write (the file picker's size). Set before the session bus starts, so the
# file-picker service it activates inherits it, like every desktop program.
export GSETTINGS_BACKEND=keyfile
# The process remains PID1 under Docker's init; preserve the shutdown trap.
eval "$(dbus-launch --sh-syntax)"
export DBUS_SESSION_BUS_ADDRESS
pids+=("$DBUS_SESSION_BUS_PID")
exec_session
