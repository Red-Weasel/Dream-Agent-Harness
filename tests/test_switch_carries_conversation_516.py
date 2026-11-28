"""DREAM-516: a model switch carries the whole conversation, bounded only by what the receiving model can hold, and
says exactly how much it could not carry.

The owner's logs: on 7 of 16 measured switches the new model was given 6-33% of the previous context (120.5K ->
9.4K tokens). The hand-over read the newest 100 messages, each cut to its first 3,000 characters, whatever the model
could hold; its notice counted only messages that were read and then did not fit, so 400 messages and 1.9M characters
handed over 9.3% of themselves with no notice at all."""
import json
import re

import pytest

from dream.core.council_context import LOAD_CEILING, Ledger, Record, Transfer, native_text, project, snapshot
from dream.core.moe import MoeConfig
from dream.memory.store import MemoryStore
from test_council_context import _block_live_io_and_models, collect, http_handoff  # noqa: F401  (fixtures)
from test_council_handoff import Backend, engine  # noqa: F401  (fixtures)

SID = 'switch-516'
TAIL = ("Tool calls and results{tools} are not carried, only the conversation's prose. Everything remains saved; "
        'the full transcript is readable with read_session (session {session}{turns}).')
CARRIED = re.compile(r'Earlier conversation: ([\d,]+) saved messages\. This model was given ([\d,]+) of them whole'
                     r'(?: and 1 shortened \(([\d,]+) characters omitted from it\))?(?:; ([\d,]+) (?:was|were) omitted)?\. ')
MARKER = re.compile(r'(.*)\n\[… ([\d,]+) characters of this message omitted here; the whole message is saved, '
                    r'read_session pages it by its source turn …\]\n(.*)', re.S)


@pytest.fixture
def store(tmp_path):
    saved = MemoryStore(tmp_path / 'switch.db')
    saved.start_session(SID)
    yield saved
    saved.close()


def conversation(store, count, size):
    """`count` saved messages of `size` characters, model and owner in turn, the owner's last. Each names itself at
    both ends, so a message cut anywhere is seen. Turn ids are 1..count."""
    texts = []
    for n in range(count):
        mark = f'MESSAGE-{n:03d}'
        texts.append(f'{mark}-HEAD ' + chr(ord('a') + n % 26) * (size - 2 * len(mark) - 12) + f' {mark}-TAIL')
        assert len(texts[-1]) == size and store.add_turn(SID, 'user' if n % 2 else 'assistant', texts[-1]) == n + 1
    return texts


def bodies(messages):
    return [json.loads(m['content']) for m in messages]


def within(limit):
    return lambda optional: len(json.dumps(optional, ensure_ascii=False)) <= limit


def test_every_message_reaches_a_model_that_can_hold_them_whole_and_in_order(store):
    texts = conversation(store, 400, 4750)
    assert sum(map(len, texts)) == 1_900_000
    transfer = snapshot(store, SID)                 # no budget given: the call the engine has always made
    assert [r.content for r in transfer.required] == [texts[-1]]
    messages, notices = project(transfer, lambda optional: True)
    assert notices == []                            # literally everything was carried whole
    carried = bodies(messages)
    assert [b['content'] for b in carried] == texts[:-1]            # oldest first, nothing cut at 3,000 characters
    assert all(b['kind'] == 'history' and b['omitted_chars'] == 0 for b in carried)
    assert [b['source'] for b in carried] == [{'session': SID, 'turn': n} for n in range(1, 400)]
    text, said = native_text(transfer, 10 ** 9)
    assert text.count('-HEAD ') == text.count('-TAIL') == 400 and len(text) > 1_900_000
    assert len(said) == 1 and 'accepted all of it is unknown' in said[0]


@pytest.mark.parametrize('limit', [12000, 60000, 360000])
def test_a_smaller_model_gets_the_newest_messages_whole_and_the_notice_counts_the_rest(store, limit):
    texts = conversation(store, 400, 4750)
    transfer = snapshot(store, SID)
    messages, notices = project(transfer, within(limit))
    assert len(json.dumps(messages, ensure_ascii=False)) <= limit
    carried = [b['content'] for b in bodies(messages)]
    assert 1 <= len(carried) < 100 and carried == texts[399 - len(carried):399]      # the newest, whole, no holes
    omitted = 399 - len(carried)
    assert notices == [f'Earlier conversation: 400 saved messages. This model was given {len(carried) + 1} of them '
                       f'whole; {omitted} were omitted. '
                       + TAIL.format(tools='', session=SID, turns=f', omitted turns 1-{omitted}')]
    text, said = native_text(transfer, limit)       # the native hand-over says the same, after its own first line
    assert said[1:] == notices and text.count('-TAIL') == len(carried) + 1


def test_one_message_larger_than_the_model_keeps_both_ends_and_says_how_much_was_cut(store):
    big = 'BIG-HEAD ' + 'm' * (50000 - 18) + ' BIG-TAIL'
    assert len(big) == 50000 and store.add_turn(SID, 'assistant', big) == 1
    transfer = snapshot(store, SID)
    messages, notices = project(transfer, within(12000))
    assert 11900 <= len(json.dumps(messages, ensure_ascii=False)) <= 12000           # the room is used, not wasted
    (body,) = bodies(messages)
    head, gone, tail = MARKER.fullmatch(body['content']).groups()
    gone = int(gone.replace(',', ''))
    assert head.startswith('BIG-HEAD ') and tail.endswith(' BIG-TAIL') and abs(len(head) - len(tail)) <= 1
    assert big.startswith(head) and big.endswith(tail) and len(head) + len(tail) == 50000 - gone
    assert body['omitted_chars'] == gone and body['source'] == {'session': SID, 'turn': 1}
    assert notices == ['Earlier conversation: 1 saved message. This model was given 0 of them whole and 1 shortened '
                       f'({gone:,} characters omitted from it). ' + TAIL.format(tools='', session=SID, turns='')]
    text, said = native_text(transfer, 12000)       # a snapshot is shortened on the native path too
    assert 'BIG-HEAD ' in text and ' BIG-TAIL' in text and len(text) <= 12000 and ' shortened (' in said[1]


def test_only_a_message_too_large_even_alone_is_shortened(store):
    texts = conversation(store, 6, 4000)            # 5 of history; each fits alone, two do not fit together
    messages, notices = project(snapshot(store, SID), within(6000))
    assert [b['content'] for b in bodies(messages)] == [texts[4]]
    assert CARRIED.match(notices[0]).groups() == ('6', '2', None, '4')


def test_a_staged_handoff_that_is_not_a_snapshot_stays_whole_or_nothing():
    # session_recovery sizes its quoted handoff by asking native_text whether it came through (DREAM-491, DREAM-498).
    staged = Transfer(history=(Record('session-a', 2 ** 63 - 1, 'assistant', 'x' * 50000, 50000),))
    assert native_text(staged, 12000)[0] == '' and native_text(staged)[0] == ''
    assert 'x' * 50000 in native_text(staged, 60000)[0]
    assert 'characters of this message omitted here' in native_text(staged, 12000, shorten=True)[0]
    assert project(staged, within(12000), shorten=False)[0] == []


def test_tool_calls_are_counted_as_not_carried_even_when_every_message_is(store):
    store.add_turn(SID, 'user', 'Find the bug.')
    store.add_turn(SID, 'tool_use', '{"path": "a.py"}', tool_name='read_file')
    store.add_turn(SID, 'tool_result', 'PRIVATE-TOOL-RESULT', tool_name='read_file')
    store.add_turn(SID, 'assistant', 'Found it.')
    store.add_turn(SID, 'user', 'Fix it.')
    messages, notices = project(snapshot(store, SID), lambda optional: True)
    assert [b['content'] for b in bodies(messages)] == ['Find the bug.', 'Found it.']
    assert 'PRIVATE-TOOL-RESULT' not in json.dumps(messages)
    assert notices == ['Earlier conversation: 3 saved messages, all given to this model whole. '
                       + TAIL.format(tools=' (2 saved)', session=SID, turns='')]


def test_messages_past_the_memory_ceiling_are_counted_not_silently_dropped(store):
    texts = conversation(store, 10, 100)
    assert LOAD_CEILING > 4 * 1_050_000             # far more characters than the largest window Dream knows
    transfer = snapshot(store, SID, ceiling=250)    # reading stops with the message that reaches the ceiling
    assert [r.content for r in transfer.history] == texts[6:9]
    messages, notices = project(transfer, lambda optional: True)
    assert [b['content'] for b in bodies(messages)] == texts[6:9]
    assert notices == ['Earlier conversation: 10 saved messages. This model was given 4 of them whole; 6 were '
                       'omitted. ' + TAIL.format(tools='', session=SID, turns=', omitted turns 1-6')]


def test_a_second_switch_recounts_instead_of_repeating_the_first_count(store):
    conversation(store, 6, 100)
    first = snapshot(store, SID)
    assert first.history[-1].ledger == Ledger(required=1, unread=0, tools=0, oldest=1)
    store.add_turn(SID, 'assistant', 'A later answer.')
    store.add_turn(SID, 'tool_result', 'done', tool_name='run_bash')
    second = snapshot(store, SID, first)
    assert [r.ledger for r in second.history if r.ledger is not None] == [Ledger(required=1, unread=0, tools=1, oldest=1)]
    assert second.history[-1].content == 'A later answer.' and second.history[-1].ledger is not None
    assert first.history == second.history[:-1]     # the count is not part of a record's identity


async def test_http_switch_tells_the_owner_the_true_counts(engine, http_handoff):
    for n in range(30):
        engine.working.log_turn('assistant' if n % 2 else 'user', f'MESSAGE-{n:02d} ' + 'x' * 4000)
    engine.working.log_turn('tool_result', 'PRIVATE-TOOL-RESULT', tool_name='run_bash')
    backend = await http_handoff(16384)
    events = await collect(engine, 'CURRENT')
    notice = next(str(e.data) for e in events if e.kind == 'system' and str(e.data).startswith('Earlier conversation: '))
    saved, whole, cut, omitted = CARRIED.match(notice).groups()
    history = [json.loads(m['content']) for m in backend._client.payloads[0]['messages']
               if m.get('name') == 'dream_council_context']
    assert saved == '30' and int(whole) >= 2 and int(whole) + bool(cut) + int(omitted) == 30
    assert len(history) == int(whole) - 1 + bool(cut)                  # the owner's latest message goes as required
    assert [b['content'][:10] for b in history if not b['omitted_chars']] == [
        f'MESSAGE-{n:02d}' for n in range(30) if n != 28][1 - int(whole):]          # the newest, in order, no holes
    assert all(len(b['content']) == 4011 for b in history if not b['omitted_chars'])   # whole, not cut at 3,000
    assert 'Tool calls and results (1 saved) are not carried' in notice and engine.session_id in notice
    assert 'PRIVATE-TOOL-RESULT' not in str(backend._client.payloads)


async def test_native_switch_carries_more_than_a_hundred_messages(engine, monkeypatch):
    texts = [f'MESSAGE-{n:03d} ' + 'y' * 48 for n in range(120)]
    for n, text in enumerate(texts):
        engine.working.log_turn('user' if n % 2 else 'assistant', text)
    native = Backend('native', [])
    engine.backend = Backend('old', [])
    async def create():
        native.set_effort(engine.effort)
        return native
    monkeypatch.setattr(engine, '_create_backend', create)
    try:
        await engine.configure_council(MoeConfig('anthropic', [], orchestrator_effort='max'), model='native-model')
        observed = await collect(engine, 'new current')
        assert all(text in native.prompts[0] for text in texts)
        said = [str(e.data) for e in observed if e.kind == 'system']
        assert any('accepted all of it is unknown' in line for line in said)
        assert not any('omitted' in line or line.startswith('Earlier conversation') for line in said)
    finally:
        await native.disconnect()
