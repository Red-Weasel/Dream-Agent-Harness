"""DREAM-602: on a local engine the owner's next message goes first; memory filing never makes it wait.

A local engine serves one request at a time. Before, a message sent while the filer's request was in flight waited
for that request, and the filing was then dropped at the request boundary. Now the filing's request is closed, the
owner's turn starts, and the filing is done again later from the same saved input: after the turn, oldest first, or
when the session is saved at the latest. A filing that has begun to write is not cut (run twice it would write
twice): it finishes. A hosted provider is as it was. Fake transports, and one loopback stand-in for the engine's
HTTP server; no model, no engine.
"""
import asyncio
import time
from types import SimpleNamespace

import pytest

from dream.core.backends import openai_compat
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.engine import Engine
from dream.core.inference_coordination import EndpointCoordinator
from dream.core.providers import Provider
from dream.memory.store import MemoryStore
from dream.memory.working import WorkingMemory
from dream.tools.context import ToolContext
from test_failure_observability import engine_server, text_reply  # noqa: F401
from test_schema_deferral import _FakeClient, _backend, _text_round, _tool

TURNS = ('first', 'second', 'third', 'fourth', 'fifth', 'sixth')
USAGE = {'prompt_tokens': 17, 'completion_tokens': 3}


def _says(text):
    return {'usage': dict(USAGE), 'choices': [{'message': {'content': text}, 'finish_reason': 'stop'}]}


def _calls(name, arguments='{}'):
    return {'usage': dict(USAGE), 'choices': [{'message': {'content': '', 'tool_calls': [
        {'id': 'c1', 'function': {'name': name, 'arguments': arguments}}]}, 'finish_reason': 'tool_calls'}]}


def _turn(text):
    return next(name for name in reversed(TURNS) if f'{name} fixture' in text)


class _Wire(_FakeClient):
    """The engine's side of the wire. Lead turns stream; the filer posts (or streams, in a session with a view); and
    /health counts the filer requests in flight the way `ie serve` counts its admission slot. `log` is what reached
    it, in order: ('lead', turn), ('filer', turn), and ('closed', turn) when the client closed a filer request
    before its answer."""

    def __init__(self):
        super().__init__([_text_round('Fixture answer.')])
        self.log = []
        self.posts = [(_says('NOTHING'), None)]     # one step per filer request: (reply, hold); the last repeats
        self.filed = []                             # the turn text each filer request carried
        self.open = 0
        self.health_calls = 0
        self.health = lambda: {'status': 'ok', 'inflight': self.open, 'queued': 0}

    def _filing(self, payload):
        reply, hold = self.posts[min(len(self.filed), len(self.posts) - 1)]
        self.filed.append(payload['messages'][1]['content'])
        turn = _turn(self.filed[-1])
        self.log.append(('filer', turn))
        return reply, hold, turn

    async def _generate(self, hold, turn):
        """The request is in flight until the engine answers it or the client closes it."""
        self.open += 1
        try:
            if hold is not None:
                await hold.wait()
        except asyncio.CancelledError:
            self.log.append(('closed', turn))
            raise
        finally:
            self.open -= 1

    def stream(self, method, url, json=None):
        if json['messages'][1]['content'].startswith('File what is durable'):
            return _FilerStream(self, *self._filing(json))
        asked = next(m['content'] for m in reversed(json['messages']) if m['role'] == 'user')
        self.log.append(('lead', _turn(asked)))
        return super().stream(method, url, json=json)

    async def post(self, url, json=None):
        reply, hold, turn = self._filing(json)
        await self._generate(hold, turn)
        return SimpleNamespace(status_code=200, json=lambda: reply)

    async def get(self, url, timeout=None):
        self.health_calls += 1
        return SimpleNamespace(status_code=200, json=self.health)

    def filer_log(self):
        return [entry for entry in self.log if entry[0] != 'lead']


class _FilerStream:
    """A filer request in its streamed form: nothing arrives until the engine answers."""

    def __init__(self, wire, reply, hold, turn):
        self.wire, self.reply, self.hold, self.turn = wire, reply, hold, turn
        self.status_code = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_lines(self):
        await self.wire._generate(self.hold, self.turn)
        for line in _text_round(self.reply['choices'][0]['message']['content']):
            yield line

    async def aread(self):
        return b''


async def collect(source):
    return [event async for event in source]


async def ask(session, text):
    """One whole owner turn. Bounded, so a turn that waits for a filing fails here instead of hanging."""
    return await asyncio.wait_for(collect(session.engine.ask(text)), 5)


async def until(predicate, seconds=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while not predicate():
        assert loop.time() < deadline, 'the expected state was not reached'
        await asyncio.sleep(0.005)


async def idle(backend):
    """The engine is idle now: let what is owed start at once (as the existing filing tests do)."""
    await backend.prepare_user_turn()
    backend._idle_work.idle_grace = 0
    backend.foreground_finished()


async def _session(tmp_path, monkeypatch, *, local):
    monkeypatch.setattr(openai_compat, '_AUTO_FILE', True)
    emitted, writes = [], []
    engine = Engine(provider='machx', model='fixture', workspace=tmp_path, emit=emitted.append)
    engine.store = MemoryStore(tmp_path / 'fixture.db')
    engine.store.start_session(engine.session_id)
    engine.working = WorkingMemory(engine.store, engine.session_id)
    engine._tool_context = ToolContext(engine.store, engine.working, None, engine.session_id, workspace=tmp_path)
    specs = {'filer': SimpleNamespace(description='filer', prompt='file', tool_names=['memory_list', 'memory_append']),
             'verifier': SimpleNamespace(description='verifier', prompt='verify', tool_names=[])}
    backend = engine.backend = _backend([_tool('memory_list'), _tool('memory_append', calls=writes)], subagents=specs)
    if local:
        backend.provider.base_url = 'http://127.0.0.1:19435/v1'
        backend._coordination_override = EndpointCoordinator('loopback:19435', root=tmp_path / 'coord')
    client = backend._client = _Wire()
    backend.enable_background_filing(emitted.append)
    backend._idle_work.idle_grace = 0
    engine._started = True
    return SimpleNamespace(engine=engine, backend=backend, client=client, emitted=emitted, writes=writes)


@pytest.fixture
async def local(tmp_path, monkeypatch):
    session = await _session(tmp_path, monkeypatch, local=True)
    try:
        yield session
    finally:
        await session.backend.close_background()
        session.engine.store.close()


@pytest.fixture
async def hosted(tmp_path, monkeypatch):
    session = await _session(tmp_path, monkeypatch, local=False)
    try:
        yield session
    finally:
        await session.backend.close_background()
        session.engine.store.close()


async def _first_filing_in_flight(session, posts):
    """One finished turn whose filing has a request in flight that does not answer by itself."""
    session.client.posts = posts
    await ask(session, 'first fixture')
    await until(lambda: ('filer', 'first') in session.client.log)
    session.backend._idle_work.idle_grace = 60      # what is owed stays put while the next turn is inspected


@pytest.mark.parametrize('streamed', [False, True])
async def test_owner_message_goes_first_and_the_cut_filing_is_done_after_the_turn(local, streamed):
    local.backend.worker_streaming = streamed       # a session with a view streams its workers' requests
    hold = asyncio.Event()
    await _first_filing_in_flight(local, [(_says('NOTHING'), hold), (_says('NOTHING'), None)])
    events = await ask(local, 'second fixture')
    assert any(event.kind == 'result' and not event.data['is_error'] for event in events)
    # The owner's request was sent while the filing had no answer: its request was closed first, not waited for.
    assert not hold.is_set()
    assert local.client.log == [('lead', 'first'), ('filer', 'first'), ('closed', 'first'), ('lead', 'second')]
    assert local.backend.coordination_status()['state'] == 'idle'
    status = local.backend.background_status()
    assert status['interrupted'] == 1 and status['queued'] == 2 and status['dropped'] == 0
    await idle(local.backend)
    await until(lambda: local.backend.background_status()['completed'] == 2)
    # Done once after the turn, oldest first, from the first turn's own saved input.
    assert local.client.filer_log()[2:] == [('filer', 'first'), ('filer', 'second')]
    assert 'first fixture' in local.client.filed[1] and 'second fixture' not in local.client.filed[1]
    assert local.client.filed[1] == local.client.filed[0]
    assert not local.backend._filings_owed and local.backend.background_status()['failed'] == 0


async def test_three_quick_messages_file_three_turns_in_order_once_each(local):
    hold = asyncio.Event()
    await _first_filing_in_flight(local, [(_says('NOTHING'), hold), (_says('NOTHING'), None)])
    await ask(local, 'second fixture')
    await ask(local, 'third fixture')
    # One request was closed, once. Nothing owed was started and cut again by the messages that followed.
    assert local.client.filer_log() == [('filer', 'first'), ('closed', 'first')]
    assert local.backend.background_status()['queued'] == 3
    await idle(local.backend)
    await until(lambda: local.backend.background_status()['completed'] == 3)
    assert local.client.filer_log()[2:] == [('filer', 'first'), ('filer', 'second'), ('filer', 'third')]
    status = local.backend.background_status()
    assert (status['interrupted'], status['dropped'], status['failed'], status['queued']) == (1, 0, 0, 0)
    assert not local.backend._filings_owed


async def test_a_filing_cut_twice_keeps_its_place_and_is_still_done_first(local):
    await _first_filing_in_flight(local, [(_says('NOTHING'), asyncio.Event()), (_says('NOTHING'), asyncio.Event()),
                                          (_says('NOTHING'), None)])
    await ask(local, 'second fixture')
    await idle(local.backend)                               # the engine is idle: the first filing starts again
    await until(lambda: local.client.filer_log().count(('filer', 'first')) == 2)
    local.backend._idle_work.idle_grace = 60
    await ask(local, 'third fixture')                       # and gives way a second time
    assert local.client.filer_log() == [('filer', 'first'), ('closed', 'first')] * 2
    await idle(local.backend)
    await until(lambda: local.backend.background_status()['completed'] == 3)
    assert local.client.filer_log()[4:] == [('filer', 'first'), ('filer', 'second'), ('filer', 'third')]
    status = local.backend.background_status()
    assert (status['interrupted'], status['dropped'], status['failed']) == (2, 0, 0)
    assert len(set(local.client.filed[:3])) == 1            # the same saved input each time


async def test_more_messages_than_the_queue_holds_lose_no_filing(local):
    local.backend._idle_work.idle_grace = 60
    for name in TURNS:
        await ask(local, f'{name} fixture')
    # Nothing was in flight, so nothing was asked of the engine and nothing was closed.
    assert local.client.filer_log() == [] and local.client.health_calls == 0
    status = local.backend.background_status()
    assert status['queued'] == local.backend._idle_work.max_pending == 4 and status['dropped'] == 0
    assert len(local.backend._filings_owed) == 6
    await idle(local.backend)
    await until(lambda: local.backend.background_status()['completed'] == 6)
    assert local.client.filer_log() == [('filer', name) for name in TURNS]
    assert local.backend.background_status()['dropped'] == 0 and not local.backend._filings_owed


async def test_a_filing_that_has_written_finishes_and_is_not_written_twice(local):
    hold = asyncio.Event()
    local.client.posts = [(_calls('memory_append', '{"p0": "one"}'), None),
                          (_calls('memory_append', '{"p0": "two"}'), hold),
                          (_says('notes - the fixture fact'), None), (_says('NOTHING'), None)]
    await ask(local, 'first fixture')
    await until(lambda: len(local.client.filed) == 2)
    assert len(local.writes) == 1
    local.backend._idle_work.idle_grace = 60
    next_turn = asyncio.create_task(collect(local.engine.ask('second fixture')))
    await asyncio.sleep(0.05)
    # Cut here and started again it would append a second time, so it is left to finish; the turn waits for it.
    assert not next_turn.done() and ('lead', 'second') not in local.client.log
    assert local.client.health_calls == 0
    hold.set()
    await asyncio.wait_for(next_turn, 5)
    # It went on past the request that was in flight, to its end; it used to be dropped at that boundary.
    assert local.client.log == [('lead', 'first')] + [('filer', 'first')] * 3 + [('lead', 'second')]
    await idle(local.backend)
    await until(lambda: local.backend.background_status()['completed'] == 2)
    assert [args for _, args in local.writes] == [{'p0': 'one'}, {'p0': 'two'}]
    assert local.client.filer_log() == [('filer', 'first')] * 3 + [('filer', 'second')]
    filed = [event.data for event in local.emitted if event.kind == 'system' and str(event.data).startswith('filed:')]
    assert filed == ['filed: notes - the fixture fact']
    assert local.backend.background_status()['interrupted'] == 0
    waits = [event.data for event in local.emitted
             if event.kind == 'system' and str(event.data).startswith('Memory filing had begun to write')]
    assert len(waits) == 1          # the one wait that is left is said


async def test_a_filing_cut_before_its_write_starts_again_and_writes_once(local):
    hold = asyncio.Event()
    await _first_filing_in_flight(local, [
        (_calls('memory_list'), None), (_says('unused'), hold),                # cut in its second request
        (_calls('memory_list'), None), (_calls('memory_append'), None), (_says('notes - the fixture fact'), None),
        (_says('NOTHING'), None)])
    await until(lambda: len(local.client.filed) == 2)
    await ask(local, 'second fixture')
    assert local.writes == [] and ('closed', 'first') in local.client.log
    await idle(local.backend)
    await until(lambda: local.backend.background_status()['completed'] == 2)
    assert len(local.writes) == 1
    assert local.client.filer_log() == [('filer', 'first'), ('filer', 'first'), ('closed', 'first'),
                                        ('filer', 'first'), ('filer', 'first'), ('filer', 'first'), ('filer', 'second')]
    # Each attempt reports the tokens of the answers it received, once: one, then three, then the second turn's one.
    usage = [event.data['usage'] for event in local.emitted if event.kind == 'background_usage']
    assert usage == [{'prompt_tokens': 17 * n, 'completion_tokens': 3 * n} for n in (1, 3, 1)]


async def test_an_engine_that_cannot_say_it_is_idle_keeps_its_request_and_the_filing_is_still_done(local):
    # Closing a request there would leave a lease nothing can clear, and the owner's message would be refused.
    local.client.health = lambda: {'status': 'ok'}
    hold = asyncio.Event()
    await _first_filing_in_flight(local, [(_calls('memory_list'), hold), (_says('NOTHING'), None)])
    next_turn = asyncio.create_task(collect(local.engine.ask('second fixture')))
    await asyncio.sleep(0.05)
    assert not next_turn.done() and ('lead', 'second') not in local.client.log      # waited for, as before
    hold.set()
    events = await asyncio.wait_for(next_turn, 5)
    assert any(event.kind == 'result' and not event.data['is_error'] for event in events)
    assert local.client.log == [('lead', 'first'), ('filer', 'first'), ('lead', 'second')]
    assert local.backend.coordination_status()['state'] == 'idle'
    assert local.backend.background_status()['queued'] == 2         # it used to be dropped at the boundary
    await idle(local.backend)
    await until(lambda: local.backend.background_status()['completed'] == 2)
    assert local.client.filer_log()[1:] == [('filer', 'first'), ('filer', 'second')]


async def test_an_engine_slow_to_stop_is_waited_for_and_the_owner_message_is_not_refused(local, monkeypatch):
    # The ordinary wait for a cut-off request gives up and refuses; a message must not be refused for Dream's own cut.
    monkeypatch.setattr(openai_compat, '_LEASE_WAIT_S', 0.0)
    monkeypatch.setattr(openai_compat, '_LEASE_POLL_S', 0.01)
    lingering = [0]

    def health():
        if ('closed', 'first') in local.client.log and lingering[0] < 3:
            lingering[0] += 1
            return {'status': 'ok', 'inflight': 1, 'queued': 0}
        return {'status': 'ok', 'inflight': local.client.open, 'queued': 0}

    local.client.health = health
    await _first_filing_in_flight(local, [(_says('NOTHING'), asyncio.Event()), (_says('NOTHING'), None)])
    events = await ask(local, 'second fixture')
    assert any(event.kind == 'result' and not event.data['is_error'] for event in events)
    assert not any(event.kind == 'error' for event in events)
    assert lingering[0] == 3 and local.client.log[-1] == ('lead', 'second')
    said = [str(event.data) for event in local.emitted if event.kind == 'system']
    assert len([line for line in said if line.startswith('Memory filing made way for your message')]) == 1
    assert len([line for line in said if line.startswith('The local engine is free after')]) == 1


async def test_an_engine_with_lanes_takes_the_owner_message_on_a_free_lane(local):
    # Several lanes: the closed request's lane is cleared by the request that takes a free one, as after any cut.
    local.backend._coordination_override.slots = 2
    await _first_filing_in_flight(local, [(_says('NOTHING'), asyncio.Event()), (_says('NOTHING'), None)])
    events = await ask(local, 'second fixture')
    assert any(event.kind == 'result' and not event.data['is_error'] for event in events)
    assert local.client.log == [('lead', 'first'), ('filer', 'first'), ('closed', 'first'), ('lead', 'second')]
    assert [record['state'] for record in local.backend._coordination_override.records()] == ['idle', 'idle']
    await idle(local.backend)
    await until(lambda: local.backend.background_status()['completed'] == 2)
    assert local.client.filer_log()[2:] == [('filer', 'first'), ('filer', 'second')]


async def test_with_filing_switched_off_a_local_turn_is_as_it_was(local, monkeypatch):
    monkeypatch.setattr(openai_compat, '_AUTO_FILE', False)
    await ask(local, 'first fixture')
    await ask(local, 'second fixture')
    assert local.client.log == [('lead', 'first'), ('lead', 'second')] and local.client.health_calls == 0
    assert getattr(local.backend, '_filings_owed', None) is None
    assert local.backend.background_status()['queued'] == 0


async def test_stop_still_stops_a_filing_at_once_and_it_is_not_started_again(local):
    # DREAM-612 changed what follows the Stop: the request is still ended at once and nothing is started again by
    # itself, but the filing is no longer dropped. It stays owed (tests/test_filing_owed_612.py does it later).
    await _first_filing_in_flight(local, [(_says('NOTHING'), asyncio.Event()), (_says('NOTHING'), None)])
    local.backend._idle_work.idle_grace = 0
    await local.backend.interrupt()
    await until(lambda: ('closed', 'first') in local.client.log)
    await until(lambda: local.backend.background_status()['interrupted'] == 1)
    await asyncio.sleep(0.05)
    assert local.client.filer_log() == [('filer', 'first'), ('closed', 'first')]
    assert len(local.backend._filings_owed) == 1 and not local.backend.background_status()['running']


async def test_hosted_provider_cuts_the_filing_as_before_and_no_longer_loses_it(hosted):
    # DREAM-612 changed the end of this sequence: the hosted filing is cut by the next message exactly as it was
    # (no wait, no health check), and is now done again after the turn instead of being lost.
    hold = asyncio.Event()
    await _first_filing_in_flight(hosted, [(_says('NOTHING'), hold), (_says('NOTHING'), None)])
    events = await ask(hosted, 'second fixture')
    assert any(event.kind == 'result' and not event.data['is_error'] for event in events)
    assert hosted.client.log == [('lead', 'first'), ('filer', 'first'), ('closed', 'first'), ('lead', 'second')]
    status = hosted.backend.background_status()
    assert status['interrupted'] == 1 and status['queued'] == 2
    await idle(hosted.backend)
    await until(lambda: hosted.backend.background_status()['completed'] == 2)
    assert hosted.client.filer_log() == [('filer', 'first'), ('closed', 'first'), ('filer', 'first'),
                                         ('filer', 'second')]
    assert hosted.client.health_calls == 0 and not hosted.backend._filings_owed


async def _two_turns_with_the_first_filing_owed(session):
    await _first_filing_in_flight(session, [(_says('NOTHING'), asyncio.Event()), (_says('NOTHING'), None)])
    await ask(session, 'second fixture')
    assert len(session.backend._filings_owed) == 2


async def test_a_saved_session_end_leaves_no_filing_owed(local, monkeypatch):
    await _two_turns_with_the_first_filing_owed(local)
    order = []

    async def consolidate(self):
        order.append(('consolidated', list(local.client.filer_log()[2:])))
        return 'fixture summary'

    async def cleanup(self):
        order.append('engine cleaned')

    monkeypatch.setattr(Engine, 'consolidate', consolidate)
    monkeypatch.setattr(Engine, '_cleanup', cleanup)
    assert await asyncio.wait_for(local.engine.stop(), 5) == 'fixture summary'
    # Both turns were filed, oldest first, before the session's memory was consolidated.
    assert order == [('consolidated', [('filer', 'first'), ('filer', 'second')]), 'engine cleaned']
    status = local.backend.background_status()
    assert status['closed'] and (status['completed'], status['dropped'], status['queued']) == (2, 0, 0)
    assert not local.backend._filings_owed


async def test_a_session_that_is_not_saved_sends_no_filing_request_at_its_end(local, monkeypatch):
    await _two_turns_with_the_first_filing_owed(local)

    async def cleanup(self):
        pass

    monkeypatch.setattr(Engine, '_cleanup', cleanup)
    await asyncio.wait_for(local.engine.stop(consolidate=False), 5)
    assert local.client.filer_log() == [('filer', 'first'), ('closed', 'first')]
    status = local.backend.background_status()
    assert status['closed'] and status['dropped'] == 2 and not local.backend._filings_owed


# --- the same hand-over across a real HTTP connection (a loopback stand-in for `ie serve`) ---------------------

def _works_until_the_client_hangs_up(h):
    """A generation that does not answer: the engine works on it until its client closes the connection, the way
    `ie serve` aborts a generation whose client has gone, and only then frees its admission slot."""
    h.connection.settimeout(0.02)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if h.connection.recv(1) == b'':
                break
        except TimeoutError:
            continue
        except OSError:
            break
    h.server.engine.hung_up = True
    h.close_connection = True


async def test_over_a_real_connection_the_cut_request_is_closed_and_the_owner_is_answered(tmp_path, monkeypatch,
                                                                                         engine_server):
    monkeypatch.setattr(openai_compat, '_AUTO_FILE', True)
    engine_server.hung_up = False
    engine_server.script = [text_reply('first answer'), _works_until_the_client_hangs_up,
                            text_reply('second answer'), lambda h: h._json(200, _says('NOTHING'))]
    provider = Provider(key='machx', label='MachX', kind='openai', base_url=engine_server.url,
                        default_api_key='not-needed')
    backend = OpenAICompatBackend(
        provider=provider, model='fixture', system_prompt='SYSTEM', tools=[], permission_cb=None,
        subagents={'filer': SimpleNamespace(description='filer', prompt='file', tool_names=[])})
    backend._coordination_override = EndpointCoordinator(f'loopback:{engine_server.port}', root=tmp_path / 'coord')
    await backend.connect()
    backend.enable_background_filing()
    backend._idle_work.idle_grace = 0
    try:
        await asyncio.wait_for(collect(backend.ask('first fixture')), 5)
        backend.foreground_finished()
        await until(lambda: engine_server.chats() == 2 and engine_server.inflight == 1)
        backend._idle_work.idle_grace = 60
        events = await asyncio.wait_for(collect(backend.ask('second fixture')), 5)
        # The engine saw its client go, freed the request, and answered the owner; nothing was refused.
        assert engine_server.hung_up and engine_server.chats() == 3
        assert any(event.kind == 'result' and not event.data['is_error'] for event in events)
        assert not any(event.kind == 'error' for event in events)
        assert backend.coordination_status()['state'] == 'idle'
        await idle(backend)
        await until(lambda: backend.background_status()['completed'] == 2)
        assert engine_server.chats() == 5 and not backend._filings_owed
    finally:
        await backend.disconnect()
