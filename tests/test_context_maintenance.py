import asyncio
import json
from dream.tools.context import ToolContext, bind_context
from test_cache_friendly_head import backend as make_backend, FakeEngine
from copy import deepcopy
import httpx
import pytest

from dream.core.context_file import ContextFile, ContextFileError
from dream.core.context_maintenance import validate_config


def test_config():
    assert validate_config({'mode': 'companion', 'schedule': 'step'})['context_manager'] == 'companion'
    for bad in ({'schedule':'bad'}, {'rewrite_tokens':True}, {'target':60,'rewrite_at':50}, {'companion_model':'x\ny'}):
        with pytest.raises(ValueError):
            validate_config(bad)


def rows():
    return [{'role':'system','content':'rules'}, {'role':'user','content':'request'},
            {'role':'assistant','content':'long old text ' * 100},
            {'role':'assistant','content':'opaque', '_provider':{'x':{}}},
            {'role':'assistant','content':'latest answer'}]


def test_snapshot_proposal_preserves_authority_and_tail(tmp_path):
    live = rows()
    mirror = ContextFile(tmp_path, 's')
    snapshot = mirror.maintenance_snapshot(live)
    assert len(snapshot['blocks']) == 1
    tail = {'role':'user','content':'new instruction'}
    result = mirror.apply_proposal(live + [tail], snapshot, {'edits':[
        {'id':snapshot['blocks'][0]['id'], 'text':'short summary'}]})
    assert result.messages[0] == live[0]
    assert result.messages[-1] == tail
    assert result.messages[3] == live[3]
    assert result.record['revision'] == 1
    assert mirror.view()['history'][-1]['tokens_after'] < mirror.view()['history'][-1]['tokens_before']


def test_proposal_refuses_stale_pinned_and_malformed(tmp_path):
    live = rows()
    mirror = ContextFile(tmp_path,'s')
    snapshot = mirror.maintenance_snapshot(live)
    for bad in ({'edits':[{'id':'m000002','text':'overwrite user'}]}, {'edits':[], 'tools':['run']}, {'edits':[{'id':snapshot['blocks'][0]['id'],'text':None}]}):
        with pytest.raises(ContextFileError):
            mirror.apply_proposal(live,snapshot,bad)
    changed = deepcopy(live)
    changed[1]['content'] = 'changed'
    with pytest.raises(ContextFileError):
        mirror.apply_proposal(changed,snapshot,{'edits':[]})
    assert mirror.revision == 0



def setup_backend(tmp_path, key='machx', mode='self', schedule='manual'):
    b = make_backend(FakeEngine(), key=key)
    b.messages = rows()
    b.context_file_owner = 's'
    b.configure_context_management({'mode': mode, 'schedule': schedule})
    binding = ToolContext(store=None, working=None, browser=None, workspace=tmp_path, session_id='s')
    return b, binding


async def finish_manual(b):
    controller = b._maintenance_controller()
    if controller.manual_task:
        await controller.manual_task
    if controller.task:
        await controller.task
    if controller.apply_task:
        await controller.apply_task
    await controller.boundary()


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['machx', 'anthropic', 'codex', 'gemini', 'grok', 'openai'])
async def test_every_owned_provider_rewrites_via_real_controller(tmp_path, provider):
    b, binding = setup_backend(tmp_path, provider)
    calls = []
    async def post(payload):
        calls.append(deepcopy(payload))
        assert 'tools' not in payload and len(payload['messages']) == 2
        blocks = json.loads(payload['messages'][1]['content'])['blocks']
        return {'choices':[{'message': {'content':json.dumps({'edits':[{'id':blocks[0]['id'],'text':'short summary'}]})}}],
                'usage': {'prompt_tokens':100,'completion_tokens':20}}
    b._context_maintenance_post = post
    with bind_context(binding):
        response = await b.request_context_review()
        assert response['maintenance']['state'] == 'queued'
        await finish_manual(b)
        status = b.context_file_status('s')
    assert len(calls) == 1
    assert status['maintenance']['result'] == 'rewritten'
    assert status['revision'] == 1
    assert b.messages[2]['content'] == 'short summary'
    assert b.messages[1]['content'] == 'request'
    assert b.messages[3]['_provider'] == {'x':{}}


@pytest.mark.asyncio
async def test_companion_runs_alongside_and_preserves_new_owner_tail(tmp_path):
    b, binding = setup_backend(tmp_path, mode='companion', schedule='step')
    started, release = asyncio.Event(), asyncio.Event()
    async def post(payload):
        started.set()
        await release.wait()
        blocks = json.loads(payload['messages'][1]['content'])['blocks']
        return {'choices':[{'message':{'content':json.dumps({'edits':[{'id':blocks[0]['id'],'text':'summary'}]})}}]}
    b._context_maintenance_post = post
    b._context_turn_active = True
    with bind_context(binding):
        await b._maintenance_controller().boundary()
        await started.wait()
        assert b.messages[2]['content'].startswith('long')
        b.messages.append({'role':'user','content':'new owner direction'})
        release.set()
        await b._context_maintenance.task
        assert b._context_maintenance.status['state'] == 'ready'
        await b._context_maintenance.boundary()
    assert b.messages[2]['content'] == 'summary'
    assert b.messages[-1]['content'] == 'new owner direction'


@pytest.mark.asyncio
async def test_off_cancels_late_companion_and_owner_mismatch_never_calls(tmp_path):
    b, binding = setup_backend(tmp_path, mode='companion', schedule='step')
    started, release = asyncio.Event(), asyncio.Event()
    async def post(payload):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            pass  # a provider which completes while cancellation arrives
        return {'choices':[{'message':{'content':'{"edits":[]}'}}]}
    b._context_maintenance_post = post
    with bind_context(binding):
        await b._maintenance_controller().boundary()
        await started.wait()
        b.configure_context_management({'mode':'off'})
        await b._context_maintenance.close()
    assert b._context_maintenance.pending is None
    assert b._context_file.revision == 0
    b.configure_context_management({'mode':'self'})
    binding.session_id = 'other'
    started.clear()
    with bind_context(binding):
        status = await b.request_context_review()
    assert status['maintenance']['result'] == 'unavailable'
    assert not started.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('reply, expected', [('{"edits":[]}', 'no_change'), ('not JSON', 'failed'),
                                            ('{"edits":[{"id":"m000002","text":"evil"}]}', 'discarded')])
async def test_noop_errors_and_bad_edits_keep_history(tmp_path, reply, expected):
    b, binding = setup_backend(tmp_path)
    async def post(_):
        return {'choices':[{'message':{'content':reply}}]}
    b._context_maintenance_post = post
    with bind_context(binding):
        await b.request_context_review()
        await finish_manual(b)
    assert b._context_maintenance.status['result'] == expected
    assert b.messages[1:] == rows()[1:]
    assert b._context_file.revision == 0
    assert b._context_maintenance.history


@pytest.mark.asyncio
async def test_machx_review_runs_without_reasoning_and_a_cut_off_reply_says_so(tmp_path):
    # DREAM-434: Qwen3.8 at xhigh reasoned through the whole 4,096-token reply on every review.
    b, binding = setup_backend(tmp_path)
    b._sampling['enable_thinking'] = True
    sent = []
    async def post(payload):
        sent.append(payload)
        return {'choices': [{'message': {'content': ''}, 'finish_reason': 'length'}]}
    b._context_maintenance_post = post
    with bind_context(binding):
        await b.request_context_review()
        await finish_manual(b)
    assert sent[0]['enable_thinking'] is False
    status = b._context_maintenance.status
    assert status['result'] == 'failed' and 'length limit' in status['error']
    assert b.messages[1:] == rows()[1:]
    (tmp_path / 'other').mkdir()
    b2, binding2 = setup_backend(tmp_path / 'other', key='openai')
    b2._context_maintenance_post = post
    with bind_context(binding2):
        await b2.request_context_review()
        await finish_manual(b2)
    assert 'enable_thinking' not in sent[1]


@pytest.mark.asyncio
@pytest.mark.parametrize('schedule,completed,tokens,expected', [
    ('manual',False,70000,0), ('turn',False,70000,0), ('turn',True,70000,1),
    ('step',False,1000,1), ('threshold',False,63000,0), ('threshold',False,64000,1),
    ('auto',False,17000,1), ('auto',True,5000,1), ('auto',False,1000,0)])
async def test_schedule_actual_requests(tmp_path, schedule, completed, tokens, expected):
    b, binding = setup_backend(tmp_path,schedule=schedule)
    calls = []
    b._ctx_fill = lambda: tokens
    async def post(payload):
        calls.append(payload)
        return {'choices':[{'message':{'content':'{"edits":[]}'}}]}
    b._context_maintenance_post = post
    with bind_context(binding):
        await b._maintenance_controller().boundary(completed=completed)
    assert len(calls) == expected
    await b.close_background()


@pytest.mark.asyncio
async def test_busy_manual_queues_then_next_request_boundary_applies(tmp_path):
    b, binding = setup_backend(tmp_path)
    b._context_turn_active = True
    calls = []
    async def post(payload):
        calls.append(payload)
        blocks = json.loads(payload['messages'][1]['content'])['blocks']
        return {'choices':[{'message':{'content':json.dumps({'edits':[{'id':blocks[0]['id'],'text':'summary'}]})}}]}
    b._context_maintenance_post = post
    with bind_context(binding):
        await b.request_context_review()
        assert not calls
        await b._context_maintenance.boundary()
    assert len(calls) == 1
    assert b.messages[2]['content'] == 'summary'


def test_settings_round_trip_and_relationship():
    from dream.core import settings
    for key, value in [('context_manager','companion'),('context_schedule','step'),
                       ('context_rewrite_tokens','65536'),('context_companion_model','model/test')]:
        settings.set_value('behaviour.' + key, value)
    policy = settings.context_policy()
    assert policy['context_manager'] == 'companion'
    assert policy['context_rewrite_tokens'] == 65536
    with pytest.raises(ValueError):
        settings.set_value('behaviour.context_target','60')

@pytest.mark.asyncio
async def test_off_during_serial_review_does_not_cancel_foreground(tmp_path):
    b, binding = setup_backend(tmp_path, schedule='step')
    started = asyncio.Event()
    async def post(_):
        started.set()
        await asyncio.Event().wait()
    b._context_maintenance_post = post
    with bind_context(binding):
        task = asyncio.create_task(b._maintenance_controller().boundary())
        await started.wait()
        b.configure_context_management({'mode':'off'})
        await task
    assert not task.cancelled()
    assert b.messages[2]['content'] == rows()[2]['content']


def test_large_block_review_preserves_unseen_suffix(tmp_path):
    live = rows()
    live[2]['content'] = 'a' * 100 + 'UNSEEN MUST SURVIVE'
    mirror = ContextFile(tmp_path,'s')
    snapshot = mirror.maintenance_snapshot(live, limit=100)
    assert snapshot['blocks'][0]['text'] == 'a' * 100
    result = mirror.apply_proposal(live,snapshot,{'edits':[{'id':snapshot['blocks'][0]['id'],'text':'summary'}]})
    assert result.messages[2]['content'] == 'summaryUNSEEN MUST SURVIVE'


@pytest.mark.asyncio
async def test_noop_review_has_durable_audit(tmp_path):
    b, binding = setup_backend(tmp_path)
    async def post(_):
        return {'choices':[{'message':{'content':'{"edits":[]}'}}]}
    b._context_maintenance_post = post
    with bind_context(binding):
        await b.request_context_review()
        await finish_manual(b)
    records = [json.loads(line) for line in b._context_file.log_path.read_text().splitlines()]
    assert records[-1]['event'] == 'context_maintenance'
    assert records[-1]['result'] == 'no_change'
    assert records[-1]['reviewed_blocks'] == 1


@pytest.mark.asyncio
async def test_isolated_transport_auth_retry_closes_without_touching_leader(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dream.core.backends import direct
    b, _ = setup_backend(tmp_path, key='codex')
    leader = SimpleNamespace(marker='unchanged')
    b._transport = leader
    requests, identities = [], []
    class Transport:
        closed = False
        async def open(self):
            pass
        async def aclose(self):
            self.closed = True
        async def post(self, payload, **kwargs):
            requests.append(kwargs)
            if len(requests) == 1:
                async def recover():
                    return {'retry':'opaque'}
                return SimpleNamespace(status_code=401, recover_auth=recover)
            return SimpleNamespace(status_code=200, json=lambda: {'choices':[]})
    transport = Transport()
    def factory(provider, model, **kwargs):
        identities.append(kwargs['session_id'])
        return transport
    monkeypatch.setattr(direct,'make_transport',factory)
    await b._context_maintenance_post({'model':'fixture','messages':[],'max_tokens':100})
    assert requests == [{}, {'retry_headers': {'retry':'opaque'}}]
    assert identities[0].startswith('s-context-')
    assert transport.closed
    assert b._transport is leader and leader.marker == 'unchanged'


@pytest.mark.asyncio
@pytest.mark.parametrize('schedule,completed', [('turn',True), ('step',False)])
async def test_one_self_review_per_boundary_even_when_each_reply_can_shrink(tmp_path, schedule, completed):
    b, binding = setup_backend(tmp_path,schedule=schedule)
    calls = []
    async def post(payload):
        calls.append(payload)
        blocks = json.loads(payload['messages'][1]['content'])['blocks']
        return {'choices':[{'message':{'content':json.dumps({'edits':[{
            'id':blocks[0]['id'], 'text':blocks[0]['text'][:-1]}]})}}]}
    b._context_maintenance_post = post
    with bind_context(binding):
        await b._maintenance_controller().boundary(completed=completed)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert len(calls) == 1
    assert b._context_file.revision == 1


@pytest.mark.asyncio
async def test_real_stop_wins_when_off_and_foreground_cancel_race(tmp_path):
    b, binding = setup_backend(tmp_path,schedule='step')
    started = asyncio.Event()
    async def post(_):
        started.set()
        await asyncio.Event().wait()
    b._context_maintenance_post = post
    with bind_context(binding):
        foreground = asyncio.create_task(b._maintenance_controller().boundary())
        await started.wait()
        b.configure_context_management({'mode':'off'})
        foreground.cancel()
        with pytest.raises(asyncio.CancelledError):
            await foreground
    await b.close_background()


def test_frontier_tool_output_can_shrink_without_changing_call_or_opaque_chain(tmp_path):
    call = {'role':'assistant','content':None,'tool_calls':[
        {'id':'call1','type':'function','function':{'name':'read_file','arguments':'{"path":"x"}'}}],
        '_provider': {'codex': {'items':[{'type':'reasoning','encrypted_content':'opaque'}]}}}
    output = {'role':'tool','tool_call_id':'call1','content':'verbose evidence ' * 200}
    live = [rows()[0],rows()[1],call,output,rows()[-1]]
    mirror = ContextFile(tmp_path,'s')
    snapshot = mirror.maintenance_snapshot(live)
    assert len(snapshot['blocks']) == 1
    result = mirror.apply_proposal(live,snapshot,{'edits':[{'id':snapshot['blocks'][0]['id'],'text':'checked evidence'}]})
    assert result.messages[2] == call
    assert result.messages[3] == {**output,'content':'checked evidence'}
    assert result.messages[-1] == live[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize('completed,pressure,schedule', [
    (False, True, 'auto'), (True, False, 'turn'), (False, True, 'manual')])
async def test_safe_boundary_waits_for_inflight_companion(tmp_path, completed, pressure, schedule):
    b, binding = setup_backend(tmp_path, mode='companion', schedule=schedule)
    b._context_turn_active = True
    started, release = asyncio.Event(), asyncio.Event()
    async def post(payload):
        started.set()
        await release.wait()
        blocks = json.loads(payload['messages'][1]['content'])['blocks']
        return {'choices':[{'message':{'content':json.dumps({'edits':[
            {'id':blocks[0]['id'], 'text':'saved evidence'}]})}}]}
    b._context_maintenance_post = post
    with bind_context(binding):
        controller = b._maintenance_controller()
        await controller.boundary(force=True)
        await started.wait()
        boundary = asyncio.create_task(controller.boundary(completed=completed, pressure=pressure))
        try:
            await asyncio.sleep(0)
            assert not boundary.done(), 'pressure/completion must wait before fallback or next request'
            b.messages.append({'role':'user', 'content':'keep this later instruction'})
            release.set()
            await boundary
            assert b.messages[2]['content'] == 'saved evidence'
            assert b.messages[-1]['content'] == 'keep this later instruction'
            assert controller.status['result'] == 'rewritten'
        finally:
            release.set()
            await asyncio.gather(boundary, return_exceptions=True)
            await b.close_background()


@pytest.mark.asyncio
async def test_pressure_waits_for_newly_due_companion_and_uses_conservative_fill(tmp_path):
    b, binding = setup_backend(tmp_path, mode='companion', schedule='auto')
    b._context_turn_active = True
    b._ctx_fill = lambda: 1000
    b._fill_bound = lambda: 200_000
    calls = []
    async def post(payload):
        calls.append(payload)
        blocks = json.loads(payload['messages'][1]['content'])['blocks']
        return {'choices':[{'message':{'content':json.dumps({'edits':[
            {'id':blocks[0]['id'], 'text':'summary'}]})}}]}
    b._context_maintenance_post = post
    with bind_context(binding):
        await b._maintenance_controller().boundary(pressure=True)
    assert len(calls) == 1
    assert b.messages[2]['content'] == 'summary'
    assert b._context_maintenance.pending is None
    await b.close_background()


@pytest.mark.asyncio
async def test_pressure_does_not_force_manual_schedule(tmp_path):
    b, binding = setup_backend(tmp_path, mode='companion', schedule='manual')
    b._fill_bound = lambda: 200_000
    async def post(_):
        pytest.fail('Manual mode must not start a review without a request')
    b._context_maintenance_post = post
    with bind_context(binding):
        await b._maintenance_controller().boundary(pressure=True)
    assert b._context_maintenance.task is None
    await b.close_background()


@pytest.mark.asyncio
@pytest.mark.parametrize('stop', [False, True])
async def test_waiting_companion_policy_change_and_stop_are_distinct(tmp_path, stop):
    b, binding = setup_backend(tmp_path, mode='companion', schedule='step')
    b._context_turn_active = True
    started = asyncio.Event()
    async def post(_):
        started.set()
        await asyncio.Event().wait()
    b._context_maintenance_post = post
    with bind_context(binding):
        controller = b._maintenance_controller()
        await controller.boundary()
        await started.wait()
        foreground = asyncio.create_task(controller.boundary(pressure=True))
        await asyncio.sleep(0)
        b.configure_context_management({'mode':'off'})
        if stop:
            foreground.cancel()
            with pytest.raises(asyncio.CancelledError):
                await foreground
        else:
            await foreground
            assert not foreground.cancelled()
        await b.close_background()
    assert b.messages[2]['content'] == rows()[2]['content']
    assert controller.pending is None


@pytest.mark.asyncio
async def test_pressure_discards_companion_if_model_identity_changes(tmp_path):
    b, binding = setup_backend(tmp_path, mode='companion', schedule='step')
    b._context_turn_active = True
    started, release = asyncio.Event(), asyncio.Event()
    async def post(payload):
        started.set()
        await release.wait()
        blocks = json.loads(payload['messages'][1]['content'])['blocks']
        return {'choices':[{'message':{'content':json.dumps({'edits':[
            {'id':blocks[0]['id'], 'text':'summary'}]})}}]}
    b._context_maintenance_post = post
    with bind_context(binding):
        controller = b._maintenance_controller()
        await controller.boundary()
        await started.wait()
        foreground = asyncio.create_task(controller.boundary(pressure=True))
        await asyncio.sleep(0)
        b.model = 'different-model'
        release.set()
        await foreground
        await b.close_background()
    assert b.messages[2]['content'] == rows()[2]['content']
    assert controller.history[-1]['result'] == 'discarded'


@pytest.mark.asyncio
async def test_pressure_review_failure_is_audited_without_retry_or_message_changes(tmp_path):
    b, binding = setup_backend(tmp_path, mode='companion', schedule='auto')
    b._context_turn_active = True
    b._fill_bound = lambda: 200_000
    calls = []
    async def post(payload):
        calls.append(payload)
        raise ValueError('private provider response must not reach audit')
    b._context_maintenance_post = post
    with bind_context(binding):
        controller = b._maintenance_controller()
        await controller.boundary(pressure=True)
        await controller.boundary(pressure=True)
        assert controller.status['result'] == 'failed'
        assert 'private provider' not in json.dumps(controller.history)
        assert b._context_file.revision == 0
        assert b.messages[1:] == rows()[1:]
        assert len(calls) == 1
        records = [json.loads(line) for line in b._context_file.log_path.read_text().splitlines()]
        assert records[-1]['result'] == 'failed'
        await b.close_background()


@pytest.mark.asyncio
async def test_auto_reviews_growth_after_shrink_from_new_size(tmp_path):
    b, binding = setup_backend(tmp_path, schedule='auto')
    b._context_turn_active = True
    b.messages[2]['content'] *= 100
    calls = []
    async def post(payload):
        calls.append(payload)
        blocks = json.loads(payload['messages'][1]['content'])['blocks']
        return {'choices':[{'message':{'content':json.dumps({'edits':[
            {'id':blocks[0]['id'], 'text':'summary'}]})}}]}
    b._context_maintenance_post = post
    with bind_context(binding):
        controller = b._maintenance_controller()
        await controller.boundary()
        assert len(calls) == 1
        after = b._fill_bound()
        assert controller.last_tokens == after
        b.messages[2]['content'] += ' newer evidence' * 6000
        await controller.boundary()
        assert len(calls) == 2
        await b.close_background()


@pytest.mark.asyncio
async def test_slow_review_uses_transport_policy_and_remains_cancellable(tmp_path, monkeypatch):
    b, binding = setup_backend(tmp_path, mode='companion', schedule='step')
    b._context_turn_active = True
    started, cancelled = asyncio.Event(), asyncio.Event()
    deadlines = []
    async def timed_wait(awaitable, timeout):
        deadlines.append(timeout)
        return await awaitable
    monkeypatch.setattr('dream.core.context_maintenance.asyncio.wait_for', timed_wait)
    async def post(_):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    b._context_maintenance_post = post
    with bind_context(binding):
        foreground = asyncio.create_task(b._maintenance_controller().boundary(pressure=True))
        try:
            await started.wait()
            assert not foreground.done()
            assert deadlines == [], 'A hard controller deadline must not override provider timeout policy'
        finally:
            foreground.cancel()
            await asyncio.gather(foreground, return_exceptions=True)
            await b.close_background()
    assert cancelled.is_set()
    assert b._context_maintenance.pending is None


@pytest.mark.asyncio
async def test_auto_threshold_keeps_companion_in_background_until_critical_boundary(tmp_path):
    b, binding = setup_backend(tmp_path, mode='companion', schedule='auto')
    b._context_turn_active = True
    b._fill_bound = lambda: b._window() * 0.6
    started, release = asyncio.Event(), asyncio.Event()
    async def post(_):
        started.set()
        await release.wait()
        return {'choices':[{'message':{'content':'{"edits":[]}'}}]}
    b._context_maintenance_post = post
    with bind_context(binding):
        foreground = asyncio.create_task(b._maintenance_controller().boundary())
        try:
            await started.wait()
            assert foreground.done(), 'Ordinary auto reviews must leave the owner free to continue'
            assert b._context_maintenance.status['execution'] == 'background_proposal'
        finally:
            release.set()
            await foreground
            await b.close_background()


@pytest.mark.asyncio
async def test_stop_rejects_late_proposal_even_if_transport_ignores_cancel(tmp_path):
    b, binding = setup_backend(tmp_path, mode='companion', schedule='step')
    b._context_turn_active = True
    started = asyncio.Event()
    async def post(payload):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass
        blocks = json.loads(payload['messages'][1]['content'])['blocks']
        return {'choices':[{'message':{'content':json.dumps({'edits':[
            {'id':blocks[0]['id'], 'text':'late summary'}]})}}]}
    b._context_maintenance_post = post
    with bind_context(binding):
        controller = b._maintenance_controller()
        foreground = asyncio.create_task(controller.boundary(pressure=True))
        await started.wait()
        foreground.cancel()
        with pytest.raises(asyncio.CancelledError):
            await foreground
        await asyncio.gather(controller.task, return_exceptions=True)
        await controller.boundary(apply_only=True)
        assert controller.pending is None
        assert b.messages[2]['content'] == rows()[2]['content']
        assert controller.status['result'] == 'cancelled'
        await b.close_background()


@pytest.mark.asyncio
@pytest.mark.parametrize('entry', ['pressure', 'completed', 'idle_manual_self', 'idle_manual_companion'])
@pytest.mark.parametrize('ignore_cancel', [False, True])
async def test_backend_interrupt_releases_review_and_fences_late_response(tmp_path, entry, ignore_cancel):
    mode = 'self' if entry == 'idle_manual_self' else 'companion'
    schedule = 'manual' if entry.startswith('idle_manual') else 'turn' if entry == 'completed' else 'step'
    b, binding = setup_backend(tmp_path, mode=mode, schedule=schedule)
    b._context_turn_active = not entry.startswith('idle_manual')
    started, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []
    async def post(payload):
        calls.append(payload)
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            if not ignore_cancel:
                raise
        blocks = json.loads(payload['messages'][1]['content'])['blocks']
        return {'choices':[{'message':{'content':json.dumps({'edits':[
            {'id':blocks[0]['id'], 'text':'must not apply after Stop'}]})}}]}
    b._context_maintenance_post = post
    with bind_context(binding):
        controller = b._maintenance_controller()
        if entry.startswith('idle_manual'):
            await b.request_context_review()
            foreground = controller.manual_task
        else:
            foreground = asyncio.create_task(controller.boundary(
                completed=entry == 'completed', pressure=entry == 'pressure'))
        try:
            await started.wait()
            proposal = controller.task
            await b.interrupt()  # The UI uses cooperative Stop, not foreground.cancel().
            _, pending = await asyncio.wait({foreground, proposal}, timeout=1)
            assert not pending, 'Backend Stop must release maintenance without a provider response'
            await asyncio.gather(foreground, proposal, return_exceptions=True)
            await asyncio.sleep(0)  # Allow the proposal callback to run, if queued.
            assert cancelled.is_set()
            assert controller.pending is None
            assert controller.apply_task is None
            assert b.messages[2]['content'] == rows()[2]['content']
            assert b._context_file.revision == 0
            assert len(calls) == 1
        finally:
            release.set()
            await asyncio.gather(foreground, return_exceptions=True)
            await b.close_background()


# --- DREAM-515: reviews that can finish, repay their re-read, back off and say what they did ---------------------
# The owner's logs: 149 reviews, 129 failed (75 cut at the reply limit, 54 "Check provider connection"), 366 of 406
# minutes spent on the failures; the 12 rewrites that applied saved 46,582 tokens and cost 1,298,973 of re-reading.

def reply(text, finish='stop'):
    return {'choices': [{'message': {'content': text}, 'finish_reason': finish}]}


def offered(payload):
    return json.loads(payload['messages'][1]['content'])['blocks']


@pytest.mark.asyncio
@pytest.mark.parametrize('ceiling, tokens', [(None, 8192), (1000, 1000)])
async def test_review_is_offered_no_more_than_its_reply_can_return(tmp_path, ceiling, tokens):
    # A 4,096-token reply used to be offered up to 48,000 characters of blocks to rewrite.
    b, binding = setup_backend(tmp_path)
    b.messages[2]['content'] = 'old text ' * 20000
    if ceiling:
        b.set_request_limits(max_output_tokens=ceiling)     # the backend's own ceiling binds a review too
    sent = []
    async def post(payload):
        sent.append(payload)
        return reply('{"edits":[]}')
    b._context_maintenance_post = post
    with bind_context(binding):
        await b.request_context_review()
        await finish_manual(b)
    assert sent[0]['max_tokens'] == tokens
    assert sum(len(block['text']) for block in offered(sent[0])) == tokens * 2


@pytest.mark.asyncio
async def test_cut_reply_keeps_its_complete_edits_and_never_the_cut_one(tmp_path):
    b, binding = setup_backend(tmp_path)
    old = [f'block {n} ' + 'old text ' * 100 for n in range(3)]
    b.messages[2:3] = [{'role': 'assistant', 'content': text} for text in old]
    ids = []
    async def post(payload):
        ids.extend(block['id'] for block in offered(payload))
        whole = json.dumps({'edits': [{'id': ids[0], 'text': 'first'}, {'id': ids[1], 'text': 'second'}]})
        return reply('```json\n' + whole[:-2] + ', {"id": "' + ids[2] + '", "text": "the limit cut thi', 'length')
    b._context_maintenance_post = post
    with bind_context(binding):
        await b.request_context_review()
        await finish_manual(b)
    status = b._context_maintenance.status
    assert (status['result'], status['edits'], status['salvaged']) == ('rewritten', 2, 2)
    assert [m['content'] for m in b.messages[2:5]] == ['first', 'second', old[2]]
    assert b._context_file.view()['history'][-1]['edited'] == ids[:2]


@pytest.mark.asyncio
# DREAM-553: a short lead-in is still read; the reply must END with its proposal (see the next test).
@pytest.mark.parametrize('wrap', ['```json\n%s\n```', 'Here are the edits [1 block]:\n%s'])
async def test_fenced_or_prefixed_json_reply_is_accepted(tmp_path, wrap):
    b, binding = setup_backend(tmp_path)
    async def post(payload):
        return reply(wrap % json.dumps({'edits': [{'id': offered(payload)[0]['id'], 'text': 'short summary'}]}))
    b._context_maintenance_post = post
    with bind_context(binding):
        await b.request_context_review()
        await finish_manual(b)
    assert b._context_maintenance.status['result'] == 'rewritten'
    assert b.messages[2]['content'] == 'short summary'


@pytest.mark.asyncio
@pytest.mark.parametrize('key, pressure, expected', [
    ('machx', False, 'skipped'), ('machx', True, 'rewritten'), ('openai', False, 'rewritten')])
async def test_rewrite_must_repay_its_reread_on_a_local_engine_unless_under_pressure(tmp_path, key, pressure, expected):
    b, binding = setup_backend(tmp_path, key=key, schedule='step')
    b.messages.append({'role': 'user', 'content': 'later work ' * 1000})    # about 2,750 tokens behind the block
    calls = []
    async def post(payload):
        calls.append(payload)
        block = offered(payload)[0]
        return reply(json.dumps({'edits': [{'id': block['id'], 'text': block['text'][:-400]}]}))   # saves 100 tokens
    b._context_maintenance_post = post
    with bind_context(binding):
        await b._maintenance_controller().boundary(pressure=pressure)
    status = b._context_maintenance.status
    assert len(calls) == 1 and status['result'] == expected
    if expected == 'skipped':
        assert status['saved'] == 100 and status['saved'] * 10 < status['reread'] and '100 tokens' in status['note']
        assert b.messages[2]['content'] == rows()[2]['content'] and b._context_file.revision == 0
    else:
        assert len(b.messages[2]['content']) == len(rows()[2]['content']) - 400 and b._context_file.revision == 1
    await b.close_background()


@pytest.mark.asyncio
async def test_no_review_is_requested_when_the_offered_blocks_cannot_repay_their_reread(tmp_path):
    b, binding = setup_backend(tmp_path, schedule='step')
    b.messages.append({'role': 'user', 'content': 'later work ' * 4000})    # 11,000 tokens behind a 350-token block
    said = []
    b._background_emit = said.append
    async def post(_):
        pytest.fail('A review that cannot repay its re-read must not hold the turn for a reply')
    b._context_maintenance_post = post
    with bind_context(binding):
        await b._maintenance_controller().boundary()
    status = b._context_maintenance.status
    assert status['result'] == 'skipped' and status['saved'] == 350 and status['reread'] > 3500
    assert not said and b._context_maintenance.failures == 0
    await b.close_background()


@pytest.mark.asyncio
@pytest.mark.parametrize('schedule', ['auto', 'step'])
async def test_failed_review_backs_off_and_two_in_a_row_pause_reviews_with_one_notice(tmp_path, schedule):
    b, binding = setup_backend(tmp_path, schedule=schedule)
    fill, calls, said = [120_000], [], []
    b._ctx_fill = lambda: fill[0]
    b._background_emit = said.append
    async def post(payload):
        calls.append(payload)
        return reply('not JSON')
    b._context_maintenance_post = post
    with bind_context(binding):
        controller = b._maintenance_controller()
        async def grown(tokens):
            fill[0] += tokens
            b.messages.append({'role': 'user', 'content': f'step at {fill[0]}'})
            await controller.boundary()
            return len(calls)
        assert await grown(0) == 1 and controller.failures == 1
        assert await grown(2048) == 1 and await grown(8192) == 1    # the old rule asked again at each of these
        assert await grown(6144) == 2 and controller.paused         # 16,384 tokens after the failure
        assert await grown(20_000) == 2 and await grown(20_000) == 2
        await b.request_context_review()                            # one the owner asks for still runs
        await finish_manual(b)
        assert len(calls) == 3
    paused = [event.data for event in said if 'paused' in event.data]
    assert len(paused) == 1 and 'not the requested JSON' in paused[0]
    assert all(event.kind == 'system' for event in said)
    await b.close_background()


@pytest.mark.asyncio
async def test_self_review_says_when_it_starts_and_what_it_did(tmp_path):
    b, binding = setup_backend(tmp_path, schedule='step')
    said = []
    b._background_emit = said.append
    async def post(payload):
        assert len(said) == 1 and 'started' in said[0].data     # said before the wait, not after it
        return reply(json.dumps({'edits': [{'id': offered(payload)[0]['id'], 'text': 'short summary'}]}))
    b._context_maintenance_post = post
    with bind_context(binding):
        await b._maintenance_controller().boundary()
    assert [event.kind for event in said] == ['system', 'system']
    assert '1 older block' in said[0].data
    assert 'finished' in said[1].data and '1 block rewritten, saving about' in said[1].data


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome, label, words', [
    (reply('{"edits":[{"id":"m000003","text":"cut he', 'length'), 'reply_cut', 'length limit'),
    (reply('not JSON'), 'invalid_json', 'not the requested JSON'),
    ({'error': {'message': 'private provider text'}}, 'provider_error', 'failed at the provider'),
    (httpx.ConnectError('private provider text'), 'provider_error', 'failed at the provider'),
    (httpx.ReadTimeout('private provider text'), 'timeout', 'timed out'),
    (TimeoutError('private provider text'), 'timeout', 'timed out')])
async def test_each_review_failure_is_named_for_what_failed(tmp_path, outcome, label, words):
    b, binding = setup_backend(tmp_path)
    said = []
    b._background_emit = said.append
    async def post(_):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    b._context_maintenance_post = post
    with bind_context(binding):
        await b.request_context_review()
        await finish_manual(b)
    status = b._context_maintenance.status
    assert (status['result'], status['failure']) == ('failed', label) and words in status['error']
    assert 'nothing applied' in said[-1].data and words in said[-1].data
    assert 'private provider' not in json.dumps(b._context_maintenance.history)
    assert b.messages[1:] == rows()[1:] and b._context_file.revision == 0


# --- DREAM-531 (independent review): only the reply's own top-level edits are salvaged from a cut reply ----------

def _cut(text):
    return {"choices": [{"finish_reason": "length", "message": {"content": text}}]}


def test_a_draft_nested_in_a_cut_reply_is_not_salvaged_as_the_proposal():
    from dream.core.context_maintenance import _ReviewFailed, _read_reply
    nested = ('{"draft": {"edits": [{"id": "m000002", "text": "a rejected draft"}]}, '
              '"edits": [{"id": "m000003", "text": "the real one, cut he')
    with pytest.raises(_ReviewFailed) as failed:
        _read_reply(_cut(nested))
    assert failed.value.kind == "reply_cut"
    prose = 'I considered {"edits": [{"id": "m000002", "text": "an example"}]} but then {"edits": [{"id": "m0'
    with pytest.raises(_ReviewFailed):
        _read_reply(_cut(prose))


def test_the_complete_edits_of_a_cut_top_level_reply_are_still_kept():
    from dream.core.context_maintenance import _read_reply
    cut = '{"edits": [{"id": "m000002", "text": "short"}, {"id": "m000003", "text": "also short"}, {"id": "m0000'
    assert _read_reply(_cut(cut)) == ({"edits": [{"id": "m000002", "text": "short"},
                                                 {"id": "m000003", "text": "also short"}]}, 2)
    assert _read_reply(_cut("```json\n" + cut))[1] == 2


def test_a_proposal_followed_by_anything_is_refused():
    # DREAM-553 (second review): an example edit, then "I make no changes" -- the example used to be applied.
    from dream.core.context_maintenance import _ReviewFailed, _read_reply
    example = ('{"edits": [{"id": "m000002", "text": "an example of the format"}]}\n'
               'On reflection these blocks are already short, so I make no changes.')
    for text in (example, '{"edits": [{"id": "m000002", "text": "x"}]}\nDone.'):
        with pytest.raises(_ReviewFailed) as failed:
            _read_reply({"choices": [{"finish_reason": "stop", "message": {"content": text}}]})
        assert failed.value.kind == "invalid_json"


def test_two_proposals_in_one_whole_reply_are_refused_and_one_with_a_lead_in_is_read():
    from dream.core.context_maintenance import _ReviewFailed, _read_reply

    def whole(text):
        return {"choices": [{"finish_reason": "stop", "message": {"content": text}}]}

    two = ('I rejected this draft: {"edits": [{"id": "m000002", "text": "draft"}]}. '
           'Final: {"edits": [{"id": "m000002", "text": "final"}]}')
    with pytest.raises(_ReviewFailed) as failed:
        _read_reply(whole(two))
    assert failed.value.kind == "invalid_json"
    assert _read_reply(whole('Here are the edits:\n{"edits": [{"id": "m000002", "text": "short"}]}')) == (
        {"edits": [{"id": "m000002", "text": "short"}]}, None)

