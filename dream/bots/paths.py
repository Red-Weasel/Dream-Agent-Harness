"""Where the bots live (DREAM-300, plan D2).

Every path is a function read at each call, never a module constant: a constant derived at import time could not be
moved by the test fixture that sets DREAM_BOTS_ROOT (tests/conftest.py, _isolate_runtime_settings explains the same
problem for config.DATA_DIR), and a test would then read ~/.local/share/dream/bots.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

# A bot's id: its folder name, the slug of its name ([a-z0-9-], up to 40 characters, never starting with a dash).
BOT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")


def root() -> Path:
    """$DREAM_BOTS_ROOT, else $XDG_DATA_HOME/dream/bots, else ~/.local/share/dream/bots."""
    override = os.environ.get("DREAM_BOTS_ROOT")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg) / "dream" / "bots"
    return Path.home() / ".local" / "share" / "dream" / "bots"


def runner_discovery() -> Path:
    """The runner's discovery file (its address and token), 0600 and replaced atomically by the runner."""
    return root() / ".runner.json"


def runner_lock() -> Path:
    """The single-instance lock of the runner."""
    return root() / ".runner.lock"


def routines_lock() -> Path:
    """The bots' own claim-before-run lock for routines (never Sleepwalk's)."""
    return root() / ".routines.lock"


def runner_settings() -> Path:
    """The runner's own settings: per-engine defaults and the picture style. Never a bot's settings.json."""
    return root() / "settings.json"
