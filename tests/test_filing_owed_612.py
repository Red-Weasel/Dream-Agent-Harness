"""DREAM-612: the owner's message goes first, and no filing is ever lost.

Follows DREAM-602 (tests/test_filing_gives_way_602.py), whose fakes these tests use.
1. The owner's Stop ends the request that runs now. It no longer costs the memory of a turn that had finished.
2. A health check that fails after Dream cut its own filing does not get the owner's message refused.
3. A hosted provider's filing, cut by the next message as it always was, stays owed and is done again.
4. The lead that is being replaced does the filing it still owes first.
5. On an engine that keeps one conversation cached, the filer's separate conversation replaced the lead's, and
   the owner's next message re-read the whole conversation: on every filed turn. There the filing is now done
   inside the lead's conversation, which only extends the cache. Measured with the suite's own cache model
   (tests/test_cache_friendly_head.py).
No model, no engine.
"""
import asyncio
import copy
from collections import deque
from types import SimpleNamespace

import httpx
import pytest

from dream.core.backends import openai_compat
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.engine import Engine
from dream.core.idle_work import IdleWorkQueue
from test_cache_friendly_head import FakeEngine, backend, tool, turn
from test_filing_gives_way_602 import (  # noqa: F401
    _Wire, _calls, _first_filing_in_flight, _says, _session, _turn, ask, collect, hosted, idle, local, until)

ASK = 'File what is durable from this turn, or answer NOTHING.'


@pytest.fixture(params=['local', 'hosted'])
async def either(request, tmp_path, monkeypatch):
    """The same session on a local engine (a lease, one request at a time) and on a hosted provider."""
    session = await _session(tmp_path, monkeypatch, local=request.param == 'local')
    try:
        yield session
    finally:
        await session.backend.close_background()
        session.engine.store.close()


def _filed(session):
    return [event.data for event in session.emitted
            if event.kind == 'system' and str(event.data).startswith('filed:')]


# --- 1. the owner's Stop ------------------------------------------------------------------------------------

class _HeldLead:
    """A lead turn's stream that does not answer: the owner stops it."""

    status_code = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_lines(self):
        await asyncio.Event().wait()
        yield ''

    async def aread(self):
        return b''


async def test_a_stop_aimed_at_a_later_turn_does_not_cost_an_earlier_turns_filing(local, monkeypatch):
    await _first_filing_in_flight(local, [(_says('NOTHING'), asyncio.Event()), (_says('NOTHING'), None)])
    answering = local.client.stream

    def held(method, url, json=None):
        local.client.log.append(('lead', _turn(next(m['content'] for m in reversed(json['messages'])
                                                    if m['role'] == 'user'))))
        return _HeldLead()

    monkeypatch.setattr(local.client, 'stream', held)
    second = asyncio.create_task(collect(local.engine.ask('second fixture')))
    await until(lambda: ('lead', 'second') in local.client.log)       # the first filing gave way to it
    await local.backend.interrupt()                                   # the owner stops the second turn
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(second, 5)
    assert len(local.backend._filings_owed) == 1
    monkeypatch.setattr(local.client, 'stream', answering)
    local.backend._idle_work.idle_grace = 0
    await ask(local, 'third fixture')
    # The first turn's filing used to end here before it sent anything: it still answered to that Stop.
    await until(lambda: local.backend.background_status()['completed'] == 2)
    assert local.client.filer_log() == [('filer', 'first'), ('closed', 'first'), ('filer', 'first'),
                                        ('filer', 'third')]
    assert not local.backend._filings_owed and local.backend.background_status()['failed'] == 0


async def test_a_stop_ends_the_filing_request_at_once_and_the_filing_stays_owed(either):
    session = either
    await _first_filing_in_flight(session, [(_says('NOTHING'), asyncio.Event()), (_says('NOTHING'), None)])
    session.backend._idle_work.idle_grace = 0
    await session.backend.interrupt()
    await until(lambda: ('closed', 'first') in session.client.log)
    await until(lambda: not session.backend.background_status()['running'])
    await asyncio.sleep(0.05)
    # Ended at once, and nothing started again by itself: what is owed waits for the next turn to finish.
    assert session.client.filer_log() == [('filer', 'first'), ('closed', 'first')]
    assert len(session.backend._filings_owed) == 1
    await ask(session, 'second fixture')
    await until(lambda: session.backend.background_status()['completed'] == 2)
    assert session.client.filer_log()[2:] == [('filer', 'first'), ('filer', 'second')]
    assert session.client.filed[1] == session.client.filed[0] and not session.backend._filings_owed


async def test_a_filing_the_owner_stopped_is_done_when_the_session_is_saved(local, monkeypatch):
    await _first_filing_in_flight(local, [(_says('NOTHING'), asyncio.Event()), (_says('NOTHING'), None)])
    await local.backend.interrupt()
    await until(lambda: ('closed', 'first') in local.client.log)
    order = []

    async def consolidate(self):
        order.append(('consolidated', list(local.client.filer_log()[2:])))
        return 'fixture summary'

    async def cleanup(self):
        pass

    monkeypatch.setattr(Engine, 'consolidate', consolidate)
    monkeypatch.setattr(Engine, '_cleanup', cleanup)
    assert await asyncio.wait_for(local.engine.stop(), 5) == 'fixture summary'
    assert order == [('consolidated', [('filer', 'first')])]
    assert local.backend.background_status()['completed'] == 1 and not local.backend._filings_owed


async def test_a_stop_does_not_end_a_filing_that_has_begun_to_write(either):
    session = either
    hold = asyncio.Event()
    session.client.posts = [(_calls('memory_append', '{"p0": "one"}'), None),
                            (_says('notes - the fixture fact'), hold), (_says('NOTHING'), None)]
    await ask(session, 'first fixture')
    await until(lambda: len(session.client.filed) == 2 and len(session.writes) == 1)
    await session.backend.interrupt()
    await asyncio.sleep(0.05)
    # Ended here it could only be started again, and would append a second time: it is left to finish.
    assert session.client.filer_log() == [('filer', 'first')] * 2
    hold.set()
    await until(lambda: session.backend.background_status()['completed'] == 1)
    assert _filed(session) == ['filed: notes - the fixture fact'] and len(session.writes) == 1
    assert session.backend.background_status()['interrupted'] == 0


# --- 2. a health check that fails after the cut -------------------------------------------------------------

async def test_a_health_check_outage_after_the_cut_does_not_get_the_owner_message_refused(local, monkeypatch):
    monkeypatch.setattr(openai_compat, '_LEASE_WAIT_S', 0.0)
    monkeypatch.setattr(openai_compat, '_LEASE_POLL_S', 0.01)
    failed = []

    def health():
        if ('closed', 'first') in local.client.log and len(failed) < 4:
            failed.append(len(failed))
            if len(failed) % 2:
                raise httpx.ReadTimeout('the health check timed out')
            return 'not a health report'
        return {'status': 'ok', 'inflight': local.client.open, 'queued': 0}

    local.client.health = health
    await _first_filing_in_flight(local, [(_says('NOTHING'), asyncio.Event()), (_says('NOTHING'), None)])
    events = await ask(local, 'second fixture')
    assert any(event.kind == 'result' and not event.data['is_error'] for event in events)
    assert not any(event.kind == 'error' for event in events)
    assert len(failed) == 4 and local.client.log[-1] == ('lead', 'second')
    assert local.backend.coordination_status()['state'] == 'idle'
    said = [str(event.data) for event in local.emitted if event.kind == 'system']
    assert len([line for line in said if 'is not answering its health check' in line]) == 1
    assert len([line for line in said if line.startswith('The local engine is free after')]) == 1


async def test_stop_ends_the_wait_for_an_engine_that_does_not_answer_its_health_check(local, monkeypatch):
    monkeypatch.setattr(openai_compat, '_LEASE_POLL_S', 0.01)

    def health():
        if ('closed', 'first') in local.client.log:
            raise httpx.ReadTimeout('the health check timed out')
        return {'status': 'ok', 'inflight': local.client.open, 'queued': 0}

    local.client.health = health
    await _first_filing_in_flight(local, [(_says('NOTHING'), asyncio.Event()), (_says('NOTHING'), None)])
    waiting = asyncio.create_task(collect(local.engine.ask('second fixture')))
    await until(lambda: any('is not answering its health check' in str(event.data) for event in local.emitted))
    assert not waiting.done()
    await local.backend.interrupt()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(waiting, 5)
    assert ('lead', 'second') not in local.client.log and len(local.backend._filings_owed) == 1


# --- 3. a hosted provider ----------------------------------------------------------------------------------

async def test_a_hosted_filing_that_has_written_goes_on_beside_the_owner_turn(hosted):
    hold = asyncio.Event()
    hosted.client.posts = [(_calls('memory_append', '{"p0": "one"}'), None),
                           (_says('notes - the fixture fact'), hold), (_says('NOTHING'), None)]
    await ask(hosted, 'first fixture')
    await until(lambda: len(hosted.client.filed) == 2 and len(hosted.writes) == 1)
    hosted.backend._idle_work.idle_grace = 60
    events = await ask(hosted, 'second fixture')              # not held up: requests are served side by side
    assert any(event.kind == 'result' and not event.data['is_error'] for event in events)
    assert not hold.is_set() and hosted.client.open == 1
    assert hosted.client.log == [('lead', 'first'), ('filer', 'first'), ('filer', 'first'), ('lead', 'second')]
    hold.set()
    await until(lambda: hosted.backend.background_status()['completed'] == 2)
    assert len(hosted.writes) == 1 and _filed(hosted) == ['filed: notes - the fixture fact']
    assert hosted.client.filer_log() == [('filer', 'first')] * 2 + [('filer', 'second')]
    assert hosted.backend.background_status()['interrupted'] == 0


async def test_a_hosted_session_that_is_saved_does_the_filing_it_owes(hosted, monkeypatch):
    await _first_filing_in_flight(hosted, [(_says('NOTHING'), asyncio.Event()), (_says('NOTHING'), None)])
    await ask(hosted, 'second fixture')
    assert len(hosted.backend._filings_owed) == 2
    order = []

    async def consolidate(self):
        order.append(list(hosted.client.filer_log()[2:]))
        return 'fixture summary'

    async def cleanup(self):
        pass

    monkeypatch.setattr(Engine, 'consolidate', consolidate)
    monkeypatch.setattr(Engine, '_cleanup', cleanup)
    assert await asyncio.wait_for(hosted.engine.stop(), 5) == 'fixture summary'
    assert order == [[('filer', 'first'), ('filer', 'second')]]
    status = hosted.backend.background_status()
    assert (status['completed'], status['dropped']) == (2, 0) and not hosted.backend._filings_owed


# --- 4. the lead is replaced --------------------------------------------------------------------------------

async def test_the_lead_that_is_replaced_does_the_filing_it_owes_before_it_is_disconnected(either, monkeypatch):
    from dream.core.moe import MoeConfig
    session = either
    session.engine._assembled_system_prompt = 'SYSTEM PROMPT'       # what Engine.start() leaves; this one never ran
    await _first_filing_in_flight(session, [(_says('NOTHING'), asyncio.Event()), (_says('NOTHING'), None)])
    await ask(session, 'second fixture')
    assert len(session.backend._filings_owed) == 2
    seen = []

    async def disconnect(self):
        seen.append((list(session.client.filer_log()[2:]), len(self._filings_owed)))
        raise RuntimeError('the fixture stops the switch here')

    monkeypatch.setattr(OpenAICompatBackend, 'disconnect', disconnect)
    with pytest.raises(RuntimeError, match='Agent disconnect failed'):
        await asyncio.wait_for(session.engine.configure_council(MoeConfig('openai', []), model='another-model'), 5)
    assert seen == [([('filer', 'first'), ('filer', 'second')], 0)]


# --- the queue's own part ------------------------------------------------------------------------------------

async def test_a_held_queue_starts_nothing_until_the_foreground_finishes_and_leaves_what_runs():
    started, release, ran = asyncio.Event(), asyncio.Event(), []
    queue = IdleWorkQueue(idle_grace=0)

    async def first():
        started.set()
        await release.wait()
        ran.append('first')

    async def second():
        ran.append('second')

    queue.enqueue(first, label='first')
    queue.enqueue(second, label='second')
    await asyncio.wait_for(started.wait(), 1)
    queue.hold()
    release.set()
    await until(lambda: not queue.snapshot()['running'])
    await asyncio.sleep(0.02)
    assert ran == ['first'] and queue.snapshot()['queued'] == 1 and queue.snapshot()['interrupted'] == 0
    queue.foreground_finished()
    await until(lambda: ran == ['first', 'second'])
    await queue.close()


# --- 5. an engine that keeps one conversation cached ---------------------------------------------------------

FILER = SimpleNamespace(name='filer', description='Memory filer.', prompt='FILER ROLE PROMPT. ' * 50,
                        tool_names=('memory_list', 'memory_read', 'memory_append'))
MEMORIES = '\n'.join(f'- memory-{i} · project · a description of memory {i} · 1,200 · v{i}' for i in range(60))
NOTHING = [{'text': 'NOTHING'}]
WRITES = [{'calls': [('memory_list', {})]}, {'calls': [('memory_read', {'name': 'notes'})]},
          {'calls': [('memory_append', {'name': 'notes', 'text': 'a fact'})]}, {'text': 'notes - a fact'}]


def _props(slots):
    out = {'default_generation_settings': {'n_ctx': 200_000}, 'total_slots': 1}
    if slots is not None:
        out['prompt_cache_slots'] = slots
    return out


def _lead(k):
    return [{'calls': [('probe', {'n': k})]}, {'text': f'Answer {k}. ' + 'The work went as follows. ' * 40}]


async def _conversation(monkeypatch, *, filing=True, lead=(), side=(), slots=1, model='MiMo-V2.6-Flash-RL-UNCENSORED',
                        writes=None):
    monkeypatch.setattr(openai_compat, '_AUTO_FILE', filing)
    engine = FakeEngine(lead=list(lead), side=list(side), props=_props(slots))
    tools = [tool('probe', lambda a: f"probe {a['n']}: " + 'line of tool output. ' * 150),
             tool('memory_list', MEMORIES), tool('memory_read', 'the memory body. ' * 400),
             tool('memory_append', 'appended', calls=writes)]
    b = backend(engine, tools=tools, subagents={'filer': FILER}, system='SYSTEM PROMPT. ' * 400, model=model)
    b.n_ctx = await b._probe_n_ctx()
    b.enable_background_filing()
    b._idle_work.idle_grace = 0
    return engine, b


async def _owner_turn(engine, b, k):
    """One owner turn and the filing after it; the requests the engine was sent for both."""
    start = len(engine.requests)
    await turn(b, f'Owner message {k}: please do step {k}.')
    b.foreground_finished()
    await until(lambda: not b.background_status()['queued'] and not b.background_status()['running'])
    return engine.requests[start:]


def _reread(requests, kind=None):
    return sum(r['prompt_tokens'] - r['cached'] for r in requests if kind is None or r['kind'] == kind)


async def _ten_turns(monkeypatch, *, filing):
    lead = [reply for k in range(1, 11) for reply in _lead(k)]
    side = [reply for k in range(1, 11) for reply in (WRITES if k in (4, 8) else NOTHING)]
    engine, b = await _conversation(monkeypatch, filing=filing, lead=lead, side=side if filing else [])
    turns = [await _owner_turn(engine, b, k) for k in range(1, 11)]
    await b.close_background()
    return engine, b, turns


async def test_ten_turns_with_filing_no_longer_re_read_the_conversation_on_every_turn(monkeypatch):
    _, plain, without = await _ten_turns(monkeypatch, filing=False)
    engine, b, filed = await _ten_turns(monkeypatch, filing=True)
    assert b.background_status()['completed'] == 10 and b.background_status()['failed'] == 0
    for k, (off, on) in enumerate(zip(without, filed), 1):
        lead_on = [r for r in on if r['kind'] == 'lead']
        if k > 1:
            # Before: `cached` was 0 here on every turn, and the whole conversation was read again.
            assert lead_on[0]['cached'] > 0, k
            assert _reread(on, 'lead') <= _reread(off), k
        # What filing adds to a turn is its own instruction and rounds, not the conversation. (A filing that
        # writes reads the memory list and one memory first: about 3,000 tokens of its own.)
        assert _reread(on) - _reread(off) < (3_500 if k in (4, 8) else 600), k
        for request in (r for r in on if r['kind'] == 'side'):
            assert request['head'] == lead_on[0]['head']                    # the lead's system text and tools
            assert request['messages'][:len(lead_on[-1]['messages'])] == lead_on[-1]['messages']
    total_off, total_on = sum(map(_reread, without)), sum(map(_reread, filed))
    # ... and it does not grow with the conversation, which more than doubled between these turns.
    assert _reread(filed[7], 'side') == _reread(filed[3], 'side')
    assert _reread(filed[9], 'side') == _reread(filed[1], 'side')
    assert total_on < 1.8 * total_off          # measured: 12,757 without filing, 21,394 with; it was 90,690
    # The eight short filings left nothing behind; the two long ones stay, marked as Dream's and not the user's.
    notes = [m for m in b.messages if m.get('name') == 'dream_verifier_instruction']
    assert len(notes) == 2 and all('not from the user' in m['content'] and ASK in m['content'] for m in notes)
    assert len(b.messages) == len(plain.messages) + 2 * (2 + 3 * 2)


def _state(b):
    """Everything plain the backend holds, by value: its history and its context accounting among it."""
    out = {}
    for name, value in vars(b).items():
        if name.startswith('_filing') or callable(value):
            continue
        if isinstance(value, (int, float, str, bool, tuple, list, dict, set, deque, type(None))):
            try:
                out[name] = copy.deepcopy(value)
            except Exception:
                continue
    return out


@pytest.mark.parametrize('filing', [NOTHING, [{'calls': [('memory_append', {'name': 'notes', 'text': 'a fact'})]},
                                              {'text': 'notes - a fact'}]], ids=['nothing', 'one write'])
async def test_a_short_filing_leaves_the_lead_exactly_as_it_was(monkeypatch, filing):
    engine, b = await _conversation(monkeypatch, lead=_lead(1) + _lead(2), side=filing + NOTHING)
    b._idle_work.idle_grace = 60
    await turn(b, 'Owner message 1: please do step 1.')
    b.foreground_finished()
    await b.prepare_user_turn()                 # stops the timer only; the filing has not started
    b._foreground_prepared = False
    before, history = _state(b), list(b.messages)
    b._idle_work.idle_grace = 0
    b.foreground_finished()
    await until(lambda: b.background_status()['completed'] == 1)
    assert [r['kind'] for r in engine.requests] == ['lead', 'lead'] + ['side'] * len(filing)
    instruction = engine.requests[2]['messages'][-1]
    assert instruction['name'] == 'dream_verifier_instruction' and 'not from the user' in instruction['content']
    assert instruction['content'].endswith(ASK) and '<turn>' not in instruction['content']   # the turn is above
    after = _state(b)
    assert {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)} == set()
    assert len(b.messages) == len(history) and all(now is was for now, was in zip(b.messages, history))
    sent = await _owner_turn(engine, b, 2)
    assert sent[0]['kind'] == 'lead' and sent[0]['cached'] >= engine.requests[1]['prompt_tokens']
    await b.close_background()


async def test_a_long_filing_stays_as_dreams_own_note_and_the_next_message_extends_the_cache(monkeypatch):
    writes = []
    engine, b = await _conversation(monkeypatch, lead=_lead(1) + _lead(2), side=WRITES + NOTHING, writes=writes)
    first = await _owner_turn(engine, b, 1)
    filer = [r for r in first if r['kind'] == 'side']
    assert len(filer) == 4 and len(writes) == 1
    kept = b.messages[len(first[1]['messages']) + 1:]              # after the turn's own last reply
    assert [m['role'] for m in kept] == ['user', 'assistant', 'tool', 'assistant', 'tool', 'assistant', 'tool',
                                         'assistant']
    assert kept[0]['name'] == 'dream_verifier_instruction' and 'not from the user' in kept[0]['content']
    assert kept[-1] == {'role': 'assistant', 'content': 'notes - a fact'}
    second = await _owner_turn(engine, b, 2)
    # Dropped, this filing would have cost the whole conversation again; kept, the next message only extends it.
    assert second[0]['kind'] == 'lead' and second[0]['cached'] >= filer[-1]['prompt_tokens']
    sent = [{**m, 'content': m.get('content') or ''} for m in second[0]['messages']]
    assert all({**note, 'content': note.get('content') or ''} in sent for note in kept)
    assert len(writes) == 1
    await b.close_background()


async def test_inside_the_conversation_only_the_filers_tools_run(monkeypatch):
    probes = []
    engine, b = await _conversation(monkeypatch, lead=_lead(1),
                                    side=[{'calls': [('probe', {'n': 99})]}, {'text': 'NOTHING'}])
    b.tools_by_name['probe'] = tool('probe', 'probed', calls=probes)
    sent = await _owner_turn(engine, b, 1)
    assert probes == [('probe', {'n': 1})]                     # the lead's call ran; the filer's did not
    refused = [m for m in sent[-1]['messages'] if m.get('role') == 'tool'][-1]
    assert 'not available to this subagent' in refused['content']
    await b.close_background()


@pytest.mark.parametrize('model,slots', [('m', 4), ('MiMo-V2.6-Flash-RL-UNCENSORED', 3),
                                         ('DeepSeek-V4.1-Flash', None), ('m', None)])
async def test_an_engine_with_more_cache_slots_or_an_unknown_one_files_in_its_own_conversation(monkeypatch,
                                                                                               model, slots):
    engine, b = await _conversation(monkeypatch, lead=_lead(1), side=NOTHING, slots=slots, model=model)
    sent = await _owner_turn(engine, b, 1)
    filer = [r for r in sent if r['kind'] == 'side']
    assert len(filer) == 1 and [m['role'] for m in filer[0]['messages']] == ['system', 'user']
    assert filer[0]['messages'][1]['content'].startswith(ASK + '\n\n<turn>\nThe user: ')
    await b.close_background()


async def test_a_filing_for_an_older_turn_is_done_inside_with_its_saved_text(monkeypatch):
    engine, b = await _conversation(monkeypatch, lead=_lead(1) + _lead(2), side=NOTHING * 2)
    b._idle_work.idle_grace = 60
    await turn(b, 'Owner message 1: please do step 1.')
    b.foreground_finished()
    await turn(b, 'Owner message 2: please do step 2.')
    b._idle_work.idle_grace = 0
    b.foreground_finished()
    await until(lambda: b.background_status()['completed'] == 2)
    older, last = [r for r in engine.requests if r['kind'] == 'side']
    lead = [r for r in engine.requests if r['kind'] == 'lead'][-1]
    for request in (older, last):                               # both inside the conversation as it stands now
        assert request['messages'][:len(lead['messages'])] == lead['messages']
    block = older['messages'][-1]['content'].split('<turn>')[1]
    assert 'Owner message 1' in block and 'Owner message 2' not in block
    assert last['messages'][-1]['content'].endswith(ASK)
    await b.close_background()


async def test_a_filing_that_cannot_be_done_inside_is_done_in_its_own_conversation(monkeypatch):
    engine, b = await _conversation(monkeypatch, lead=_lead(1), side=NOTHING)
    b._idle_work.idle_grace = 60
    await turn(b, 'Owner message 1: please do step 1.')
    b.n_ctx = b._ctx_fill() + 64                                # no room left in the conversation for a filing
    b._idle_work.idle_grace = 0
    b.foreground_finished()
    await until(lambda: b.background_status()['completed'] == 1)
    filer = [r for r in engine.requests if r['kind'] == 'side']
    assert len(filer) == 1 and [m['role'] for m in filer[0]['messages']] == ['system', 'user']
    assert '<turn>' in filer[0]['messages'][1]['content'] and b.background_status()['failed'] == 0
    await b.close_background()


class _InsideWire(_Wire):
    """The 602 wire for a filing done inside the lead's conversation: the turn is named by the filing's own
    instruction (its saved text when it carries one, else the owner's last message above it)."""

    def _filing(self, payload):
        reply, hold = self.posts[min(len(self.filed), len(self.posts) - 1)]
        instruction = next(m for m in reversed(payload['messages'])
                           if m.get('name') == 'dream_verifier_instruction')
        text = instruction['content']
        if '<turn>' not in text:
            before = payload['messages'][:payload['messages'].index(instruction)]
            text = next(m['content'] for m in reversed(before) if m['role'] == 'user')
        self.filed.append(instruction['content'])
        self.log.append(('filer', _turn(text)))
        return reply, hold, _turn(text)


async def test_a_filing_cut_inside_the_conversation_is_done_again_once_and_writes_nothing_twice(local):
    wire = local.backend._client = _InsideWire()
    local.client = wire
    local.backend._server_props, local.backend._server_props_model = {'prompt_cache_slots': 1}, local.backend.model
    hold = asyncio.Event()
    await _first_filing_in_flight(local, [(_calls('memory_list'), None), (_says('unused'), hold),
                                          (_calls('memory_list'), None), (_calls('memory_append'), None),
                                          (_says('notes - the fixture fact'), None), (_says('NOTHING'), None)])
    await until(lambda: len(wire.filed) == 2)
    history = list(local.backend.messages)
    await ask(local, 'second fixture')
    assert ('closed', 'first') in wire.log and local.writes == []
    assert local.backend.messages[:len(history)] == history      # the cut filing left nothing in the conversation
    await idle(local.backend)
    await until(lambda: local.backend.background_status()['completed'] == 2)
    assert wire.filer_log() == [('filer', 'first')] * 2 + [('closed', 'first')] + [('filer', 'first')] * 3 + [
        ('filer', 'second')]
    assert len(local.writes) == 1 and _filed(local) == ['filed: notes - the fixture fact']
    assert '<turn>' not in wire.filed[0] and '<turn>' in wire.filed[2]      # done again from its saved text
