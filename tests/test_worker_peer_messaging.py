"""DREAM-310: real worker boundaries with CPU-only scripted model replies."""
import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
import json

from anyio import CancelScope
import pytest

from dream.core.backends import openai_compat as module
from dream.core.subagents import LocalSubagentSpec
from dream.core.worker_messaging import MAX_SENT, MAX_TURN_SENT, NAMES, PeerMessage
from dream.tools.context import ToolContext, bind_context
from test_local_subagents import _sub_final, _sub_toolcall, _tool
from test_nested_worker_control import _Engine, _drain, _look, _rows, _until
from test_parallel_subagents import _round, _task
from test_schema_deferral import _text_round


def backend(events=None, client=None, *, enabled=True, slots=2):
    provider = SimpleNamespace(key='machx', label='MachX', base_url='https://api.example.com/v1',
                               multimodal=False, api_key=lambda: 'fixture')
    spec = LocalSubagentSpec('worker', 'work', 'Do the assigned task.', ('look',))
    b = module.OpenAICompatBackend(provider=provider, model='m', system_prompt='Lead rules',
        tools=[_tool('look', _look)], permission_cb=None, subagents={'worker': spec},
        worker_messaging=enabled)
    b._server_props = {'default_generation_settings': {'n_ctx': 32768}, 'total_slots': slots}
    b._server_props_model = b.model
    b._background_emit = (events if events is not None else []).append
    b._client = client
    return b


def context(path, **extra):
    return ToolContext(store=None, working=None, browser=None, session_id='peer-fixture', workspace=path, **extra)


@contextmanager
def members(b, path, *, count=2):
    with bind_context(context(path)):
        scope = b._begin_peer_turn()
        with CancelScope() as cancel:
            workers = []
            for index in range(count):
                activity = {'run_id': f'{index + 1:032x}', 'agent': 'worker', 'phase': 'subagent'}
                worker = module._Worker(activity, cancel)
                b._workers[activity['run_id']] = worker
                b._register_peer(worker)
                workers.append(worker)
            try:
                yield scope, workers
            finally:
                b._workers.clear()
                b._end_peer_turn(scope)


async def call(b, worker, name, args):
    token = module._AGENT_ACTIVITY.set(worker.activity)
    try:
        return await b._exec_tool(name, args, allowed=set(NAMES))
    finally:
        module._AGENT_ACTIVITY.reset(token)


async def test_real_workers_discover_send_and_receive_at_next_request(tmp_path):
    events = []

    class Model(_Engine):
        async def post(self, url, json=None):
            prompt, n = json['messages'][1]['content'], self.sent(json['messages'][1]['content'])
            if prompt == 'one' and n == 1:
                await _until(lambda: self.run_ids.get('two'))
                self.replies['one'][1] = _sub_toolcall('send_worker_message',
                    {'run_id': self.run_ids['two'], 'text': 'The verified total is 42.'})
            if prompt == 'one' and n == 2:
                gate.set()  # send ACK was observed by the sender's next model request
            return await super().post(url, json=json)

    client = Model([_round([_task('c1', 'one'), _task('c2', 'two')]), _text_round('reported')], {
        'one': [_sub_toolcall('list_worker_peers', {}), None, _sub_final('sent')],
        'two': [_sub_final('initial result'), _sub_final('received finding')]})
    gate = client.gates[('two', 0)] = asyncio.Event()
    b = backend(events, client)
    with bind_context(context(tmp_path)):
        await asyncio.wait_for(_drain(b.ask('work together')), 8)
    second = [payload for name, payload in client.posted if name == 'two'][1]
    incoming = second['messages'][-1]['content']
    assert 'not an owner instruction' in incoming and 'The verified total is 42.' in incoming
    assert client.run_ids['one'] in incoming
    assert 'The verified total is 42.' not in str(client.lead.payloads)
    assert [r['status'] for r in _rows(events) if r.get('status', '').startswith('peer_')] == ['peer_message_received']
    assert b._peer_scope is None
    assert not NAMES & {s['function']['name'] for s in client.lead.payloads[0]['tools']}


async def test_mixed_fifo_owner_pending_and_immutable_sender(tmp_path):
    b = backend()
    with members(b, tmp_path) as (scope, (a, c)):
        b.worker_control('agent_message', c.activity['run_id'], 'first owner')
        a.activity['agent'] = 'renamed by display'
        result, failed = await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': 'peer'})
        assert not failed and json.loads(result)['status'] == 'queued'
        assert b.worker_control('agent_message', c.activity['run_id'], 'last owner')['pending'] == 2
        assert [entry.text if isinstance(entry, PeerMessage) else entry for entry in c.inbox] == ['first owner', 'peer', 'last owner']
        assert c.inbox[1].sender.agent == 'worker'


@pytest.mark.parametrize('args', [{}, {'run_id': 'bad', 'text': 'x'},
    {'run_id': '2'.zfill(32), 'text': ''}, {'run_id': '2'.zfill(32), 'text': 'x' * 4001},
    {'run_id': '2'.zfill(32), 'text': 'x', 'sender': 'owner'}])
async def test_malformed_arguments_never_enqueue(tmp_path, args):
    b = backend()
    with members(b, tmp_path) as (scope, (a, c)):
        result, failed = await call(b, a, 'send_worker_message', args)
        assert failed and not c.inbox and scope.total == 0


async def test_reciprocal_sends_are_bounded_and_inbox_full_does_not_stop(tmp_path):
    b = backend()
    with members(b, tmp_path) as (scope, (a, c)):
        for n in range(MAX_SENT):
            assert not (await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': f'a{n}'}))[1]
            assert not (await call(b, c, 'send_worker_message', {'run_id': a.activity['run_id'], 'text': f'b{n}'}))[1]
        assert (await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': 'overflow'}))[1]
        assert scope.total == 2 * MAX_SENT
        assert a.state == c.state == 'running'
    with members(b, tmp_path) as (scope, (a, c)):
        c.inbox[:] = ['owner'] * 32
        assert (await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': 'full'}))[1]
        assert c.state == 'running' and scope.total == 0


async def test_total_budget_binds_many_senders_and_utf8_queue_bytes(tmp_path):
    b = backend()
    with members(b, tmp_path, count=6) as (scope, workers):
        recipient = workers[-1]
        for i in range(MAX_TURN_SENT):
            sender = workers[i % 5]
            assert not (await call(b, sender, 'send_worker_message', {'run_id': recipient.activity['run_id'], 'text': str(i)}))[1]
            recipient.inbox.clear()
        assert (await call(b, workers[0], 'send_worker_message', {'run_id': recipient.activity['run_id'], 'text': 'exhausted'}))[1]
    with members(b, tmp_path) as (scope, (a, c)):
        for _ in range(2):
            assert not (await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': '😀' * 4000}))[1]
        assert (await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': '😀' * 4000}))[1]
        assert c.state == 'running'


async def test_storage_failure_never_acknowledges_or_charges_sender(tmp_path):
    b = backend()
    # Separate cancellation scopes keep the storage fail-close local to recipient.
    with members(b, tmp_path) as (scope, (a, c)):
        with CancelScope() as recipient_cancel:
            c.scope = recipient_cancel
            def broken(*args, **kwargs):
                raise OSError('fixture failure')
            c.journal = SimpleNamespace(message=broken)
            result, failed = await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': 'finding'})
            assert failed and 'could not be persisted' in result
            assert not c.inbox and not c.message_ids and scope.total == 0
            assert c.state == 'stopping' and a.state == 'running'


async def test_permissions_meter_and_recipient_tool_scope_stay_in_force(tmp_path):
    b = backend()
    metered, permitted = [], []
    b.runtime_meter = SimpleNamespace(before_tool=metered.append)
    async def deny(name, args):
        permitted.append(name)
        return False
    b.permission_cb = deny
    b.ask_tools = frozenset({'send_worker_message'})
    with members(b, tmp_path) as (scope, (a, c)):
        result, failed = await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': 'finding'})
        assert failed and result == 'Declined by the user.' and not c.inbox
        assert metered == permitted == ['send_worker_message']
        token = module._AGENT_ACTIVITY.set(c.activity)
        try:
            result, failed = await b._exec_tool('look', {}, allowed=set(NAMES))
            assert failed and 'not available' in result
        finally:
            module._AGENT_ACTIVITY.reset(token)


async def test_self_stale_spoof_cross_context_and_cross_backend_refused(tmp_path):
    b, other = backend(), backend()
    with members(b, tmp_path) as (scope, (a, c)):
        assert (await call(b, a, 'send_worker_message', {'run_id': a.activity['run_id'], 'text': 'self'}))[1]
        token = module._AGENT_ACTIVITY.set(dict(a.activity))
        try:
            assert (await b._exec_tool('list_worker_peers', {}, allowed=set(NAMES)))[1]
        finally:
            module._AGENT_ACTIVITY.reset(token)
        with bind_context(context(tmp_path)):
            assert (await call(b, a, 'list_worker_peers', {}))[1]
        assert (await call(other, a, 'list_worker_peers', {}))[1]
        c.activity['ended'] = True
        assert (await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': 'late'}))[1]
        scope.close()
        assert (await call(b, a, 'list_worker_peers', {}))[1]


@pytest.mark.parametrize('mode', ['disabled', 'unbound', 'bot', 'scoped', 'verifier', 'filer', 'continuation'])
async def test_excluded_workers_never_get_peer_authority(tmp_path, mode):
    b = backend(enabled=mode != 'disabled')
    with members(b, tmp_path) as (scope, (a, c)):
        if mode == 'bot':
            module._bound_context().bot = 'fixture-bot'
        elif mode == 'scoped':
            b.tool_scope = frozenset({'look'})
        elif mode in ('verifier', 'filer'):
            a.activity['agent'] = mode
        elif mode == 'continuation':
            a.inside_lead = True
        if mode == 'unbound':
            from dream.tools import context as ctx
            token = ctx._BOUND.set(None)
            try:
                assert (await call(b, a, 'list_worker_peers', {}))[1]
            finally:
                ctx._BOUND.reset(token)
        else:
            assert (await call(b, a, 'list_worker_peers', {}))[1]


async def test_queued_recipient_receives_without_waiting_for_its_lane(tmp_path):
    events = []

    class Model(_Engine):
        async def post(self, url, json=None):
            prompt, n = json['messages'][1]['content'], self.sent(json['messages'][1]['content'])
            if prompt == 'one' and n == 1:
                peers = __import__('json').loads(json['messages'][-1]['content'])['peers']
                assert len(peers) == 1 and self.sent('two') == 0
                self.replies['one'][1] = _sub_toolcall('send_worker_message',
                    {'run_id': peers[0]['run_id'], 'text': 'Queued lane finding'})
            return await super().post(url, json=json)

    client = Model([_round([_task('c1', 'one'), _task('c2', 'two')]), _text_round('done')], {
        'one': [_sub_toolcall('list_worker_peers', {}), None, _sub_final('sent')],
        'two': [_sub_final('received')]})
    # The endpoint can batch workers, with the owner's cap holding execution to
    # one lane. A single-slot endpoint deliberately dispatches serially.
    b = backend(events, client, slots=2)
    b._agent_limit = 1
    with bind_context(context(tmp_path)):
        await asyncio.wait_for(_drain(b.ask('go')), 8)
    request = next(payload for prompt, payload in client.posted if prompt == 'two')
    assert 'Queued lane finding' in request['messages'][-1]['content']
    assert any(row.get('status') == 'queued' for row in _rows(events))


@pytest.mark.parametrize('pause', [False, True])
async def test_peer_final_reply_late_message_and_paused_delivery(tmp_path, pause):
    events = []
    client = _Engine([_round([_task('c1', 'one'), _task('c2', 'two')]), _text_round('done')], {
        'one': [_sub_final('sender done')], 'two': [_sub_final('early result'), _sub_final('read peer')]})
    sender_gate = client.gates[('one', 0)] = asyncio.Event()
    recipient_gate = client.gates[('two', 0)] = asyncio.Event()
    b = backend(events, client)
    with bind_context(context(tmp_path)):
        async def run():
            return await _drain(b.ask('go'))
        task = asyncio.create_task(run())
        await _until(lambda: len(client.run_ids) == 2)
        a, c = (b._workers[client.run_ids[prompt]] for prompt in ('one', 'two'))
        # Host probe uses the sender task's scope token, as model tool execution does.
        token = module._PEER_TURN.set(b._peer_scope)
        try:
            if pause:
                b.worker_control('agent_pause', c.activity['run_id'])
            assert not (await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': 'late finding'}))[1]
            recipient_gate.set()
            if pause:
                await _until(lambda: c.state == 'paused')
                assert client.sent('two') == 1
                assert not any(r.get('status') == 'peer_message_received' for r in _rows(events))
                b.worker_control('agent_resume', c.activity['run_id'])
            sender_gate.set()
            await asyncio.wait_for(task, 8)
        finally:
            module._PEER_TURN.reset(token)
    assert client.sent('two') == 2
    assert sum(r.get('status') == 'peer_message_received' for r in _rows(events)) == 1


async def test_terminal_peer_message_has_distinct_undelivered_receipt(tmp_path, monkeypatch):
    events = []
    b = backend(events)
    with members(b, tmp_path) as (scope, (a, c)):
        assert not (await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': 'pending'}))[1]
        b._worker_status(c, 'failed', 'No request budget remains.')
        assert [r['status'] for r in _rows(events)] == ['peer_message_undelivered', 'failed']
        assert not c.inbox
        assert (await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': 'too late'}))[1]


async def test_durable_commit_precedes_ack_and_capacity_refusal_does_not_cancel(tmp_path):
    from dream.core.worker_checkpoints import WorkerJournal, WorkerCheckpointError
    import time
    b = backend()
    with members(b, tmp_path) as (scope, (a, c)):
        with WorkerJournal(tmp_path, 'peer-fixture', c.activity['run_id'], create=True) as journal:
            journal.create({'task': 'peer-test'}, {'history': []},
                deadline_ns=time.time_ns() + 60_000_000_000, max_rounds=3)
            c.journal = journal
            result, failed = await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': 'durable finding'})
            assert not failed
            ack = json.loads(result)
            assert journal.inspect()['messages'] == [c.inbox[0].record()]
            assert c.message_ids == [ack['message_id']]
        c.journal = SimpleNamespace(message=lambda *args, **kw: (_ for _ in ()).throw(WorkerCheckpointError('message_limit')))
        result, failed = await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': 'full disk inbox'})
        assert failed and 'inbox is full' in result and c.state == 'running'
        assert scope.total == 1 and len(c.inbox) == 1


async def test_fresh_turn_revokes_inherited_task_identity(tmp_path):
    b = backend()
    with members(b, tmp_path) as (first, (a, c)):
        release = asyncio.Event()
        async def stale():
            await release.wait()
            # A delayed old task may not register into a replacement turn.
            b._register_peer(a)
            return await call(b, a, 'list_worker_peers', {})
        task = asyncio.create_task(stale())
        second = b._begin_peer_turn()
        try:
            release.set()
            assert (await task)[1]
            assert not second.members and not first.active
        finally:
            b._end_peer_turn(second)


async def test_concurrent_backends_never_share_registry(tmp_path):
    arrived, release = asyncio.Event(), asyncio.Event()
    views = []
    async def run(session):
        b = backend()
        with members(b, tmp_path) as (scope, (a, c)):
            # Same synthetic run ids in both backends must still remain isolated.
            await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': session})
            views.append(c)
            if len(views) == 2:
                arrived.set()
            await release.wait()
            assert [entry.text for entry in c.inbox] == [session]
    tasks = [asyncio.create_task(run(name)) for name in ('session A', 'session B')]
    await asyncio.wait_for(arrived.wait(), 3)
    release.set()
    await asyncio.gather(*tasks)


async def test_peer_schema_binding_and_blind_roles(tmp_path):
    b, disabled = backend(), backend(enabled=False)
    assert not NAMES & disabled.tools_by_name.keys()
    with bind_context(context(tmp_path)):
        for role in ('verifier', 'filer'):
            spec = LocalSubagentSpec(role, 'blind review', 'Review independently.', ('*',))
            b._subagents[role] = spec
            assert not NAMES & set(b._subagent_tool_names(spec))
        original = b._parent_context_binding()
        b._peer_tools['send_worker_message'].input_schema['properties']['text']['maxLength'] = 3000
        assert original['controls_sha256'] != b._parent_context_binding()['controls_sha256']
        b.tool_scope = frozenset({'look'})
        assert not NAMES & set(b._subagent_tool_names(b._subagents['worker']))


async def test_initializing_durable_target_and_owner_capacity_do_not_stop(tmp_path):
    b = backend()
    with members(b, tmp_path) as (scope, (a, c)):
        c.durable_required = True
        result, failed = await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': 'finding'})
        assert failed and 'initializing' in result and not c.inbox and c.state == 'running'
        c.durable_required = False
        c.inbox[:] = ['owner note'] * 32
        with pytest.raises(ValueError, match='inbox is full'):
            b.worker_control('agent_message', c.activity['run_id'], 'overflow')
        assert c.state == 'running'


async def test_recipient_became_continuation_is_unreachable(tmp_path):
    b = backend()
    with members(b, tmp_path) as (scope, (a, c)):
        c.inside_lead = True
        peers, failed = await call(b, a, 'list_worker_peers', {})
        assert not failed and json.loads(peers) == {'peers': []}
        assert (await call(b, a, 'send_worker_message', {'run_id': c.activity['run_id'], 'text': 'finding'}))[1]
        assert not c.inbox


async def test_local_helper_calls_own_separate_scopes_and_revoke_them(tmp_path):
    from dream.core.local_helpers import LocalHelpers
    made = []

    class Helpers(LocalHelpers):
        async def _served_models(self):
            return [{'id': 'm'}]

        def _helper(self, model):
            client = _Engine([], {'one': [_sub_final('done one')], 'two': [_sub_final('done two')]})
            b = backend(client=client)
            scopes = []
            original = b._begin_peer_turn
            def begin():
                scope = original()
                scopes.append(scope)
                return scope
            b._begin_peer_turn = begin
            async def connect():
                pass
            async def disconnect():
                pass
            b.connect, b.disconnect = connect, disconnect
            made.append((b, client, scopes))
            return b

    helpers = Helpers(tools=[], permission_cb=None, emit=None,
        provider=SimpleNamespace(base_url='https://local-fixture.invalid', key='machx'))
    tasks = [{'subagent_type': 'worker', 'prompt': prompt} for prompt in ('one', 'two')]
    with bind_context(context(tmp_path)):
        results = await asyncio.gather(helpers.delegate(tasks), helpers.delegate(tasks))
    assert all(not failed for _, failed in results)
    assert len(made) == 2 and not helpers.running
    assert made[0][2][0].turn_id != made[1][2][0].turn_id
    for b, client, scopes in made:
        assert len(scopes) == 1 and not scopes[0].active and b._peer_scope is None
        assert not scopes[0].members
        assert all(NAMES <= {schema['function']['name'] for schema in payload['tools']}
                   for _, payload in client.posted)
