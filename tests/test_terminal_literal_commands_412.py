import asyncio
from io import StringIO
from types import SimpleNamespace

import pytest
from rich.console import Console

from dream.tui.app import App


def run_command(command):
    output = StringIO()
    app = App.__new__(App)
    app.engine = SimpleNamespace(store=None)
    app.renderer = SimpleNamespace(console=Console(file=output, force_terminal=False, width=200))
    assert asyncio.run(app._command(command)) is False
    return output.getvalue()


def test_help_preserves_argument_brackets():
    output = run_command('/help')
    assert '/profile [preset]' in output
    assert '/loop [interval] [prompt]' in output


@pytest.mark.parametrize('word', ['[bold]x', '[/red]', ':smile:', r'\[x]'])
def test_unknown_commands_are_literal(word):
    assert f'unknown command: /{word}' in run_command('/' + word)


def test_unknown_command_does_not_emit_terminal_escape():
    assert '\x1b' not in run_command('/\x1b[2J')
