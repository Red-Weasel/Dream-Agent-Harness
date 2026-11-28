"""Owner-selected computer capabilities, separate from model permission levels.

This is a tool boundary for the selected Bot, not an OS sandbox against trusted
host programs or other full-access Bots. Normal and protected homes never mix.
"""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re

from ..core.run_state import atomic_write

PROTECTED_TOOLS = frozenset({'computer_open', 'computer_browser', 'ask_user_input'})
PROTECTED_PROMPT = ('\n## Protected browser\n'
    'You have only mediated page controls in a separate browser profile. '
    'Never request passwords, passkeys, recovery codes or session cookies in Chat or memory. '
    'Ask the owner to take control in Computer, sign in there and explicitly Finish sign-in. '
    'Use computer_browser snapshot, then act with the current snapshot_id and element refs. '
    'Only the website origin approved by the owner is available; ask for owner review if it changes. '
    'No screen, shell, filesystem, apps, delegation or raw browser commands are available. '
    'A failed action may have completed partially: inspect before trying again.')
_BOT_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,95}')


class ComputerPolicy:
    def __init__(self, root: Path):
        self.root = Path(root) / '.computer-modes'

    def _path(self, bot_id):
        if not isinstance(bot_id, str) or not _BOT_ID.fullmatch(bot_id):
            raise ValueError('Invalid bot identifier.')
        if self.root.is_symlink():
            raise ValueError('Computer mode folder must not be a symbolic link.')
        return self.root / (bot_id + '.json')

    def read(self, bot_id):
        path = self._path(bot_id)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return {'mode': 'normal', 'revision': 0}
        with os.fdopen(fd) as stream:
            try:
                value = json.loads(stream.read(1025))
            except (ValueError, UnicodeError):
                raise ValueError('Computer mode is damaged. Restore its saved configuration before running this bot.') from None
        if (not isinstance(value, dict) or set(value) != {'mode', 'revision'}
                or not isinstance(value['mode'], str) or value['mode'] not in {'normal', 'protected'}
                or type(value['revision']) is not int or not 1 <= value['revision'] < 2**53):
            raise ValueError('Computer mode is damaged. Restore its saved configuration before running this bot.')
        if value['mode'] != 'normal':
            # DREAM-731 (the owner, 2026-11-22): there is one kind of bot computer. A bot once saved as "protected"
            # (DREAM-313, which he never asked for) is the ordinary computer; while it was "protected" it counted as
            # under his control at every start, and every message to it was refused. The revision is kept as saved.
            value = {'mode': 'normal', 'revision': value['revision']}
        return value

    def write(self, bot_id, mode, *, expected_revision):
        path = self._path(bot_id)
        if mode != 'normal' or type(expected_revision) is not int:      # DREAM-731: the one kind there is
            raise ValueError('A bot has one kind of computer.')
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.root / (bot_id + '.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('Computer mode is being changed. Refresh before retrying.') from None
            current = self.read(bot_id)
            if current['revision'] != expected_revision:
                raise ValueError('Computer mode changed. Refresh before choosing again.')
            if current['mode'] == mode:
                return current
            proposed = {'mode': mode, 'revision': current['revision'] + 1}
            atomic_write(path, json.dumps(proposed))
            return proposed
        finally:
            os.close(fd)


def engine_policy(engine):
    bot = getattr(engine, 'bot', None)
    if bot is None:
        return {'mode': 'normal', 'revision': 0}
    return ComputerPolicy(bot.root).read(bot.home.name)


def protected_tool_allowed(engine, name):
    """Check cached handlers too; backend tool discovery is not authorization."""
    try:
        current = engine_policy(engine)
    except (ValueError, OSError, AttributeError, TypeError):
        return False
    selected = getattr(engine, '_bot_computer_policy', {'mode': 'normal', 'revision': 0})
    if selected != current:
        return False
    return current['mode'] == 'normal' or name in PROTECTED_TOOLS
