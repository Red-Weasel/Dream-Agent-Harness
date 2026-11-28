"""DREAM-450: after a model switch or a Recover the model is given as much of the conversation as it can hold.

The owner, 2026-11-14: [feedback].
A switch to a native model carried 12,000 characters whatever the model; Recover gave any model the last 10
messages cut to 1,200 characters each while the screen showed everything."""
import re
from types import SimpleNamespace

from dream.core import session_recovery
from dream.core.council_context import Record, Transfer, native_limit, native_text
from dream.core.providers import get_provider
from test_session_recovery import engine, saved  # noqa: F401  (fixtures)


def test_the_carry_over_follows_the_model_not_a_fixed_twelve_thousand():
    claude = SimpleNamespace(provider=get_provider('anthropic'), model='claude-opus-5-5', backend=None)
    assert native_limit(claude) == 360000
    unknown = SimpleNamespace(provider=get_provider('anthropic'), model='some-future-model', backend=None)
    assert native_limit(unknown) == 60000
    by_argument = SimpleNamespace(provider=get_provider('anthropic'), model='claude-opus-5-5',
                                  backend=SimpleNamespace(adapter=SimpleNamespace(stdin_payload=lambda prompt: None)))
    assert native_limit(by_argument) == 40000          # one command-line argument holds 128 KiB at most


def test_a_switch_to_a_large_model_carries_the_last_hundred_messages():
    history = Transfer(history=tuple(Record('session-a', 1000 + n, 'assistant', f'MESSAGE-{n:03d} ' + 'x' * 2880, 2893)
                                     for n in range(100)))
    small, small_notices = native_text(history)
    assert 'MESSAGE-000' not in small and any('omitted' in notice for notice in small_notices)
    text, notices = native_text(history, 360000)
    assert 'MESSAGE-000' in text and 'MESSAGE-099' in text and len(notices) == 1


def test_recover_gives_the_model_the_conversation_not_ten_clipped_messages(engine):
    from dream.core.backends.cli_agent import CliAgentBackend, adapter_for
    saved(engine)
    for n in range(40):
        engine.store.add_turn('prior', 'user' if n % 2 == 0 else 'assistant', f'MESSAGE-{n:02d} ' + 'detail ' * 80)
    engine.store.add_turn('prior', 'assistant', 'LONG-START ' + 'middle ' * 3000 + ' LONG-END')
    engine.backend = CliAgentBackend(adapter_for('codex'), system_prompt='Keep.', cwd=str(engine.workspace))
    result = session_recovery.resume(engine, 'prior')
    limit = native_limit(engine)
    projected, notices = native_text(engine._pending_handoff, limit)
    assert projected and len(projected) <= limit
    for marker in ('MESSAGE-00', 'MESSAGE-39', 'LONG-START', 'LONG-END', 'detail detail detail'):
        assert marker in projected, marker
    notice = result['notices'][0]
    given = re.search(r'given the last (\d+) of (\d+) saved messages \(1 long one shortened in the middle\)', notice)
    assert given and given.group(1) == given.group(2) and int(given.group(1)) >= 41, notice
