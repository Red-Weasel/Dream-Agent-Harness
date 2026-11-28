#!/bin/bash
set -euo pipefail
umask 077
case "${DREAM_COMPUTER_BROWSER:-brave}" in
    brave) browser_command=brave-browser; browser_profile="$HOME/.brave-profile"; browser_landing=brave://newtab/ ;;
    chromium) browser_command=chromium; browser_profile="$HOME/.browser-profile"; browser_landing=chrome://newtab/ ;;
    *) echo 'Unsupported computer browser' >&2; exit 64 ;;
esac
protected_flags=()
if [[ "${DREAM_COMPUTER_PROTECTED:-0}" == 1 ]]; then
    browser_profile="$HOME/.protected-browser-profile"
    browser_landing=about:blank
    # Fresh launches reapply privacy preferences before starting the process.
    protected_flags=(--disable-extensions --disable-sync --disable-save-password-bubble
        --disable-features=AutofillServerCommunication,PasswordManagerOnboarding,PasswordLeakDetection)
elif [[ "${DREAM_COMPUTER_PROTECTED:-0}" != 0 ]]; then
    echo 'Invalid protected computer mode' >&2; exit 64
fi
# One admission point for cold starts and relaunches. The helper securely opens
# a regular lock file and execs this same script with FD9, retaining our PID.
# Its bounded initial fitter releases that lock when profile/CDP is ready.
if [[ "${1:-}" != --serialized ]]; then
    exec python3 /opt/dream-computer/maximize-browser.py --serialize "$0" "$browser_profile"
fi
# Chromium forwards subsequent launches into the existing process, so ancestry
# cannot identify the resulting window. Create one through CDP instead: the
# returned target/window IDs distinguish it from concurrent user windows.
if [[ -L "$browser_profile/SingletonLock" ]]; then
    if python3 /opt/dream-computer/maximize-browser.py --existing "$browser_profile" "$browser_landing"; then
        exit 0
    else
        launch_status=$?
        # Only a missing/stale singleton permits a fresh launch. An uncertain
        # create response must not result in duplicate windows.
        [[ "$launch_status" == 3 ]] || exit "$launch_status"
    fi
fi
if [[ "${DREAM_COMPUTER_PROTECTED:-0}" == 1 ]]; then
    # Profile initialization is a pre-launch operation, not a concurrent edit of
    # a running Chromium's preferences. Existing-profile launches return above.
    python3 /opt/dream-computer/protected_browser.py configure-profile
fi
# Fluxbox maximizes every normal browser window as it appears, through Dream's
# rules in ~/.fluxbox/apps (setup-desktop.py); --start-maximized alone is
# unreliable. The helper's single request after this launch's window is managed
# remains for a home whose rules are missing. Chromium applies --window-size to
# every window it opens, pop-ups included, so it stays smaller than the screen:
# it is the size of a pop-up and of a window the owner restores, and both must
# keep their title bar and edges reachable.
# Opening the browser uses its New Tab page without editing preferences.
# The container supplies isolation; the browser's setuid sandbox cannot run with
# cap-drop/no-new-privileges. CDP stays on the container's loopback interface.
browser_class='^([Bb]rave-browser|[Cc]hromium)$'
existing_windows=$(xdotool search --onlyvisible --class "$browser_class" 2>/dev/null || true)
python3 /opt/dream-computer/maximize-browser.py "$$" "$browser_class" "$existing_windows" "$browser_profile" 9 &
exec "$browser_command" --no-sandbox --disable-dev-shm-usage --no-first-run \
    --no-default-browser-check --password-store=basic --user-data-dir="$browser_profile" \
    --remote-debugging-address=127.0.0.1 --remote-debugging-port=9222 \
    --window-position=0,0 --window-size=1200,700 --start-maximized "${protected_flags[@]}" "$browser_landing" 9>&-
