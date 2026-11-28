#!/bin/bash
set -euo pipefail
umask 077
mkdir -p "$HOME/.firefox-profile"
browser_class='^[Ff]irefox(-esr)?$'
existing_windows=$(xdotool search --onlyvisible --class "$browser_class" 2>/dev/null || true)
python3 /opt/dream-computer/maximize-browser.py "$$" "$browser_class" "$existing_windows" &
exec firefox-esr --profile "$HOME/.firefox-profile" about:blank
