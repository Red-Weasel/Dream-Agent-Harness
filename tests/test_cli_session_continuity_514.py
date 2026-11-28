"""DREAM-514: the provider's CLI owns the conversation, so Dream checks what it is told about it.

A continued turn that comes back under a different session id is reported and, when nothing has happened in it
yet, sent again once as a first turn. A session counts as holding Dream's system prompt only once a turn that
sent it has ended well. Every child here is a fixture script written by the test: no installed CLI, sign-in,
network or model is used.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from dream.core.backends.cli_agent import CliAgentBackend, adapter_for

SYSTEM = 'FIXTURE-SYSTEM-PROMPT'

# The stand-in CLI. It records each call (its arguments and, where the adapter sends one, its stdin) BEFORE it
# prints anything, then runs the test's own lines. Those see `n` (this call's number, from 0), `argv`, and
# `say(obj)`, which prints one stream record.
_FAKE = '''#!/usr/bin/python3
import json, sys, time
from pathlib import Path
calls = Path(__file__).with_name('calls')
calls.mkdir(exist_ok=True)
n = len(list(calls.glob('*.json')))
argv = sys.argv[1:]
(calls / f'{n:02d}.json').write_text(json.dumps({'argv': argv, 'stdin': STDIN}))
def say(obj):
    print(json.dumps(obj), flush=True)
'''

# Per CLI: the lines that open a stream under a session id and answer, the argument that asks to continue a
# session, and where the prompt travels. `{sid}` is a Python expression evaluated inside the fake.
_CLIS = {
    'codex': SimpleNamespace(
        stdin=True, resume='resume', prompt=lambda call: call['stdin'],
        opening="say({'type': 'thread.started', 'thread_id': SID})",
        answer="say({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': f'answer {n}'}})\n"
               "say({'type': 'turn.completed', 'usage': USAGE})"),
    'gemini': SimpleNamespace(
        stdin=False, resume='--resume', prompt=lambda call: call['argv'][call['argv'].index('-p') + 1],
        opening="say({'type': 'init', 'session_id': SID, 'model': 'fixture-model'})",
        answer="say({'type': 'message', 'role': 'assistant', 'content': f'answer {n}', 'delta': True})\n"
               "say({'type': 'result', 'status': 'success', 'stats': {}})"),
    'antigravity': SimpleNamespace(
        stdin=True, resume='--conversation',
        prompt=lambda call: json.loads(call['stdin'])['message']['content'],
        opening="say({'event': 'init', 'conversation_id': SID, 'init': {}})",
        answer="say({'event': 'step_update', 'step_update': {'conversation_id': SID, 'step_index': 1,\n"
               "     'step_type': 'agent_response', 'state': 'DONE', 'text_delta': f'answer {n}'}})\n"
               "say({'event': 'result', 'result': {'status': 'SUCCESS', 'response': f'answer {n}'}})"),
    'grok': SimpleNamespace(
        stdin=False, resume='-r', prompt=lambda call: call['argv'][call['argv'].index('-p') + 1],
        opening='',                # Grok reports its session id only when the turn ends
        answer="say({'type': 'text', 'data': f'answer {n}'})\n"
               "say({'type': 'end', 'stopReason': 'EndTurn', 'sessionId': SID})"),
}


def cli_backend(tmp_path, key, body, *, sid="f'session-{n}'", usage='{}'):
    """A backend whose CLI is a fixture script. `body` is the fake's own lines; OPENING and ANSWER in it stand
    for that CLI's stream opening and its answer, under the session id expression `sid`."""
    cli = _CLIS[key]
    lines = (body.replace('OPENING', cli.opening or 'pass').replace('ANSWER', cli.answer)
             .replace('SID', sid).replace('USAGE', usage))
    script = tmp_path / 'fixture-cli'
    script.write_text(_FAKE.replace('STDIN', 'sys.stdin.read()' if cli.stdin else "''") + lines + '\n')
    script.chmod(0o700)
    adapter = adapter_for(key)
    adapter.cmd = str(script)       # an absolute path to the fixture; never the installed CLI
    return CliAgentBackend(adapter, system_prompt=SYSTEM, cwd=str(tmp_path), idle_timeout=20)


def calls(tmp_path, key):
    cli = _CLIS[key]
    made = [json.loads(path.read_text()) for path in sorted((tmp_path / 'calls').glob('*.json'))]
    return [SimpleNamespace(prompt=cli.prompt(call), argv=call['argv'],
                            resumes=(call['argv'][call['argv'].index(cli.resume) + 1]
                                     if cli.resume in call['argv'] else None)) for call in made]


async def turn(backend, prompt):
    async with asyncio.timeout(15):          # a child Dream should have stopped must not stall the suite
        return [event async for event in backend.ask(prompt)]


def kinds(events):
    return [event.kind for event in events]


# A CLI that never continues a session: every call opens under a new id. On a continued call it then works for a
# long time on the bare prompt before it replies, as a model without Dream's instructions would.
_NEVER_CONTINUES = '''
OPENING
if RESUME in argv:
    time.sleep(60)
    say(LATE)
ANSWER
'''


@pytest.mark.parametrize('key', ['codex', 'gemini', 'antigravity'])
async def test_replaced_session_is_reported_and_the_turn_sent_again_once_as_a_first_turn(tmp_path, key):
    late = {'codex': "{'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'UNPRIMED-REPLY'}}",
            'gemini': "{'type': 'message', 'role': 'assistant', 'content': 'UNPRIMED-REPLY', 'delta': True}",
            'antigravity': "{'event': 'step_update', 'step_update': {'conversation_id': SID, 'step_index': 0, "
                           "'step_type': 'agent_response', 'state': 'DONE', 'text_delta': 'UNPRIMED-REPLY'}}"}[key]
    backend = cli_backend(tmp_path, key, _NEVER_CONTINUES.replace('RESUME', repr(_CLIS[key].resume))
                          .replace('LATE', late))
    # DREAM-553: sending a turn again is off unless an adapter declares that its CLI runs nothing before its
    # session record is read. This test covers the mechanism for such an adapter.
    backend.adapter.replays_unstarted_turn = True
    assert backend.provider_session_id is None

    first = await turn(backend, 'first')
    assert kinds(first) == ['text_delta', 'assistant_done', 'result'] and first[-1].data['is_error'] is False
    assert backend.provider_session_id == 'session-0'

    second = await turn(backend, 'second')
    # The owner is told in plain words, then gets the answer of the turn that was sent again.
    assert kinds(second) == ['system', 'text_delta', 'assistant_done', 'result']
    assert backend.provider_label in second[0].data and 'started a new session' in second[0].data
    assert "earlier conversation is not in that session's memory" in second[0].data
    assert 'sending this message again' in second[0].data
    assert second[1].data == 'answer 2' and second[-1].data['is_error'] is False
    assert 'UNPRIMED-REPLY' not in str(second)             # the bare-prompt child was stopped, not waited for
    made = calls(tmp_path, key)
    assert [(call.resumes, call.prompt) for call in made] == [
        (None, f'{SYSTEM}\n\nfirst'),                      # a first turn carries the system prompt
        ('session-0', 'second'),                           # the continued turn went out bare, and was replaced
        (None, f'{SYSTEM}\n\nsecond'),                     # sent again ONCE, as a first turn
    ]
    # The rerun came back under yet another id. It is adopted, not chased: there is no second rerun.
    assert backend.provider_session_id == 'session-2'

    third = await turn(backend, 'third')                   # the same CLI does it again: again exactly one rerun
    assert kinds(third) == ['system', 'text_delta', 'assistant_done', 'result']
    made = calls(tmp_path, key)
    assert [(call.resumes, call.prompt) for call in made[3:]] == [
        ('session-2', 'third'), (None, f'{SYSTEM}\n\nthird')]
    assert backend.provider_session_id == 'session-4'


async def test_session_id_that_only_arrives_at_the_end_is_reported_and_primed_with_the_next_turn(tmp_path):
    # Grok names its session in the closing record. By then the model has answered, so the turn is not sent again.
    backend = cli_backend(tmp_path, 'grok', 'ANSWER', sid="'session-a' if n == 0 else 'session-b'")
    await turn(backend, 'first')
    assert backend.provider_session_id == 'session-a'

    second = await turn(backend, 'second')
    assert kinds(second) == ['text_delta', 'assistant_done', 'system', 'result']
    assert 'started a new session' in second[2].data and "not in that session's memory" in second[2].data
    assert 'with your next message' in second[2].data
    assert second[-1].data['is_error'] is False and backend.provider_session_id == 'session-b'

    third = await turn(backend, 'third')                   # continues the new session, with the system prompt
    fourth = await turn(backend, 'fourth')                 # which that session now holds: bare again
    assert 'system' not in kinds(third) + kinds(fourth)
    assert [(call.resumes, call.prompt) for call in calls(tmp_path, 'grok')] == [
        (None, f'{SYSTEM}\n\nfirst'), ('session-a', 'second'),
        ('session-b', f'{SYSTEM}\n\nthird'), ('session-b', 'fourth')]


_FIRST_TURN_FAILS = '''
OPENING
if n == 0:
    say({'type': 'error', 'message': 'usage limit reached'})
    say({'type': 'turn.failed', 'error': {'message': 'usage limit reached'}})
    sys.exit(1)
ANSWER
'''


async def test_failed_first_turn_does_not_mark_the_session_primed(tmp_path):
    backend = cli_backend(tmp_path, 'codex', _FIRST_TURN_FAILS, sid="'thread-kept'")

    first = await turn(backend, 'first')
    # The provider's reason is a note when the stream reports it, the turn's error, and the result's reason.
    assert kinds(first) == ['system', 'error', 'result']
    assert first[0].data == first[1].data == 'usage limit reached'
    final = first[2].data
    assert final['is_error'] is True and final['error'].startswith('usage limit reached')
    assert final['error'].count('usage limit reached') == 1 and 'exited 1' in final['error']
    assert backend.provider_session_id == 'thread-kept'

    second = await turn(backend, 'second')                 # the session exists, but never got a turn through
    third = await turn(backend, 'third')
    assert kinds(second) == kinds(third) == ['text_delta', 'assistant_done', 'result']
    assert [(call.resumes, call.prompt) for call in calls(tmp_path, 'codex')] == [
        (None, f'{SYSTEM}\n\nfirst'),
        ('thread-kept', f'{SYSTEM}\n\nsecond'),            # still carries the system prompt
        ('thread-kept', 'third'),                          # only a turn that ended well made it primed
    ]


async def test_replaced_session_is_not_sent_again_when_the_turn_already_carried_the_system_prompt(tmp_path):
    # The first turn fails, so the next one continues its session WITH the system prompt. The CLI answers from a
    # new session: the owner is told, but that session has just been given the prompt and nothing is sent twice.
    body = _FIRST_TURN_FAILS.replace("    say({'type': 'error', 'message': 'usage limit reached'})\n", '')
    backend = cli_backend(tmp_path, 'codex', body, sid="f'thread-{min(n, 1)}'")
    assert (await turn(backend, 'first'))[-1].data['is_error'] is True

    second = await turn(backend, 'second')
    assert kinds(second) == ['system', 'text_delta', 'assistant_done', 'result']
    assert 'started a new session' in second[0].data and "not in that session's memory" in second[0].data
    assert 'again' not in second[0].data and 'next message' not in second[0].data
    assert second[-1].data['is_error'] is False and backend.provider_session_id == 'thread-1'

    third = await turn(backend, 'third')
    assert 'system' not in kinds(third)
    assert [(call.resumes, call.prompt) for call in calls(tmp_path, 'codex')] == [
        (None, f'{SYSTEM}\n\nfirst'), ('thread-0', f'{SYSTEM}\n\nsecond'), ('thread-1', 'third')]


async def test_codex_usage_count_that_starts_over_on_a_continued_turn_is_a_new_session(tmp_path):
    # Same thread id every time, but the thread's running usage count goes DOWN on the second call.
    backend = cli_backend(tmp_path, 'codex', 'OPENING\nANSWER', sid="'thread-same'",
                          usage="{'input_tokens': [900, 100, 150][n], 'output_tokens': [9, 1, 2][n]}")
    first = await turn(backend, 'first')
    assert first[-1].data['usage_counter_reset'] is False

    second = await turn(backend, 'second')
    assert kinds(second) == ['text_delta', 'assistant_done', 'system', 'result']
    assert 'restarted its usage count' in second[2].data and 'started a new session' in second[2].data
    assert "not in that session's memory" in second[2].data and 'with your next message' in second[2].data
    assert second[-1].data['is_error'] is False and second[-1].data['usage_counter_reset'] is True

    third = await turn(backend, 'third')
    assert 'system' not in kinds(third)
    assert [(call.resumes, call.prompt) for call in calls(tmp_path, 'codex')] == [
        (None, f'{SYSTEM}\n\nfirst'), ('thread-same', 'second'), ('thread-same', f'{SYSTEM}\n\nthird')]


async def test_provider_session_id_is_read_only_and_is_what_the_engine_reports(tmp_path):
    from dream.core.engine import Engine

    backend = cli_backend(tmp_path, 'codex', 'OPENING\nANSWER', sid="'thread-kept'")
    status = lambda: Engine.connection_status(SimpleNamespace(backend=backend))  # noqa: E731
    assert backend.provider_session_id is None and status()['provider_session_id'] is None
    await turn(backend, 'first')
    assert backend.provider_session_id == 'thread-kept' == status()['provider_session_id']
    with pytest.raises(AttributeError):
        backend.provider_session_id = 'set-from-outside'
    assert backend.provider_session_id == 'thread-kept'


# --- DREAM-530 (independent review): a turn the CLI has already begun is never sent again ------------------------

_ALREADY_WORKING = '''
if RESUME in argv:
    # the new session's id and the first thing it did arrive together, before Dream has read either
    sys.stdout.write(json.dumps({'type': 'thread.started', 'thread_id': SID}) + '\\n' + json.dumps(
        {'type': 'item.completed', 'item': {'id': 'c1', 'type': 'command_execution', 'command': 'touch made-once',
                                             'aggregated_output': '', 'exit_code': 0, 'status': 'completed'}}) + '\\n')
    sys.stdout.flush()
else:
    OPENING
ANSWER
'''


async def test_a_replaced_session_that_has_already_done_something_is_not_sent_again(tmp_path):
    backend = cli_backend(tmp_path, 'codex', _ALREADY_WORKING.replace('RESUME', repr(_CLIS['codex'].resume)))
    first = await turn(backend, 'first')
    assert first[-1].data['is_error'] is False and backend.provider_session_id == 'session-0'

    second = await turn(backend, 'second')
    said = [event.data for event in second if event.kind == 'system']
    assert any('started a new session' in text for text in said)          # the owner is still told
    assert not any('sending this message again' in text for text in said)
    assert second[-1].kind == 'result' and second[-1].data['is_error'] is False
    # the command the new session ran was run ONCE: the continued call is the last call there is
    assert [call.resumes for call in calls(tmp_path, 'codex')] == [None, 'session-0']


# --- DREAM-553 (second review): by default a replaced session is reported and the turn is NOT sent again ----------

_ANSWERS_IN_A_NEW_SESSION = '''
OPENING
ANSWER
'''


@pytest.mark.parametrize('key', ['codex', 'gemini', 'antigravity'])
async def test_by_default_a_replaced_session_is_reported_and_the_turn_runs_once(tmp_path, key):
    backend = cli_backend(tmp_path, key, _ANSWERS_IN_A_NEW_SESSION)      # every call opens under a new id
    assert backend.adapter.replays_unstarted_turn is False
    first = await turn(backend, 'first')
    assert first[-1].data['is_error'] is False and backend.provider_session_id == 'session-0'

    second = await turn(backend, 'second')
    said = [event.data for event in second if event.kind == 'system']
    assert any('started a new session' in text and "Dream's instructions will go with your next message" in text
               for text in said)
    assert not any('sending this message again' in text for text in said)
    assert second[-1].data['is_error'] is False
    made = calls(tmp_path, key)
    assert [(call.resumes, call.prompt) for call in made] == [
        (None, f'{SYSTEM}\n\nfirst'), ('session-0', 'second')]            # the continued turn ran ONCE

    await turn(backend, 'third')                                         # ... and the instructions go with the next
    assert calls(tmp_path, key)[2].prompt == f'{SYSTEM}\n\nthird'

