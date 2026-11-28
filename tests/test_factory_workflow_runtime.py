"""Executable Factory graphs use fake terminals, never launch processes/models."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from dream.gui.factory_nodes import FactoryNodes


class Board:
    def __init__(self, path):
        self.workspace = lambda: path
        self.nodes = {key: SimpleNamespace(id=key, profile='dream', state='ready', address=('fake', 'fake'), bridge_token=key, launch_generation=1) for key in ('build', 'review')}
        self.links = {}
        self.receipts, self.handoffs, self.calls = {}, {}, []
        self.factory = FactoryNodes(self)
        self.response = 'queued'

    def node(self, key):
        return self.nodes[key]

    async def send(self, target, prompt, message_id):
        self.calls.append((target, prompt, message_id))
        durable = json.loads((self.workspace() / '.dream/factory.json').read_text())
        assert any(a.get('message_id') == message_id for r in durable['workflow_runs'] for a in r['activations'])
        receipt = dict(id=message_id, target=target, state=self.response, result='', error='')
        self.receipts[message_id] = receipt
        self.factory.receipt(receipt)
        return receipt


@pytest.fixture
async def board(tmp_path):
    board = Board(tmp_path)
    yield board
    await board.factory.shutdown()


async def action(board, action, **data):
    return await board.factory.action(dict(action=action, revision=board.factory.revision, **data))


async def node(board, key, kind='prompt', prompt='{{input}}', **config):
    await action(board, 'factory_create', id=key, title=key, kind=kind, prompt=prompt, config=config)


async def flow(board, source, target, port='out'):
    await action(board, 'factory_flow_link', source=source, target=target, source_port=port)


async def start(board, start='build', key='run', text='Build this', **extra):
    await action(board, 'factory_workflow_start', run_id=key, start=start, input=text, **extra)
    await drain()
    return board.factory.workflow_runs[key]


async def drain():
    for _ in range(30):
        await asyncio.sleep(0)


async def finish(board, result='pass', state='completed', **extra):
    terminal, _, message = board.calls[-1]
    board.factory.receipt(dict(id=message, target=terminal, state=state, result=result, error='', **extra))
    await drain()


async def test_build_review_route_executes_saved_intents_once(board):
    await node(board, 'decision', 'route', operator='json_equals', field='decision', value='pass')
    await node(board, 'done', 'output')
    await flow(board, 'build', 'review')
    await flow(board, 'review', 'decision')
    await flow(board, 'decision', 'done', 'true')
    run = await start(board)
    assert [c[0] for c in board.calls] == ['build']
    await finish(board, 'Built change')
    assert [c[:2] for c in board.calls] == [('build', 'Build this'), ('review', 'Built change')]
    await finish(board, '{"decision":"pass"}')
    assert run['state'] == 'completed' and run['output'] == '{"decision":"pass"}'
    await finish(board, '{"decision":"pass"}')
    await start(board)
    assert len(board.calls) == 2
    assert board.factory.owns_receipt(board.calls[0][2])


@pytest.mark.parametrize('result,port', [('pass', 'true'), ('changes', 'false')])
async def test_text_branches_are_explicit(board, result, port):
    await node(board, 'route', 'route', operator='text_equals', value='pass')
    await node(board, 'yes', 'output')
    await node(board, 'no', 'output')
    await flow(board, 'route', 'yes', 'true')
    await flow(board, 'route', 'no', 'false')
    run = await start(board, 'route', text=result)
    assert run['state'] == 'completed'
    assert run['activations'][0]['chosen_port'] == port
    assert not board.calls


@pytest.mark.parametrize('value', ['not json', '{"other":"pass"}', '{"decision":NaN}'])
async def test_bad_json_uses_error_branch(board, value):
    await node(board, 'route', 'route', operator='json_equals', value='pass')
    await node(board, 'problem', 'output')
    await flow(board, 'route', 'problem', 'error')
    run = await start(board, 'route', text=value)
    assert run['activations'][0]['chosen_port'] == 'error'
    assert run['state'] == 'completed'


async def test_unconnected_result_is_visible_block_not_guessed_success(board):
    await node(board, 'route', 'route')
    run = await start(board, 'route', text='changes')
    assert run['state'] == 'blocked' and 'false' in run['error']


async def test_pause_keeps_inflight_result_and_resume_dispatches_once(board):
    await node(board, 'done', 'output')
    await flow(board, 'build', 'review')
    await flow(board, 'review', 'done')
    await start(board)
    await action(board, 'factory_workflow_control', run_id='run', command='pause')
    await finish(board, 'Built')
    run = board.factory.workflow_runs['run']
    assert run['state'] == 'paused' and run['activations'][0]['output'] == 'Built'
    assert len(board.calls) == 1
    await action(board, 'factory_workflow_control', run_id='run', command='resume')
    await drain()
    assert [call[0] for call in board.calls] == ['build', 'review']
    await finish(board, 'Reviewed')
    assert run['state'] == 'completed'


async def test_stop_blocks_late_completion_and_preserves_receipt_ownership(board):
    await flow(board, 'build', 'review')
    await start(board)
    message = board.calls[0][2]
    assert board.factory.reserves_terminal('build')
    await action(board, 'factory_workflow_control', run_id='run', command='stop')
    assert board.factory.reserves_terminal('build')
    await finish(board)
    assert len(board.calls) == 1
    assert board.factory.workflow_runs['run']['state'] == 'stopped'
    assert board.factory.owns_receipt(message)
    assert not board.factory.reserves_terminal('build')


async def test_approval_each_activation_exact_boolean_and_no_reuse(board):
    await node(board, 'approve', 'approval')
    await node(board, 'repeat', 'retry', limit=1)
    await node(board, 'done', 'output')
    await flow(board, 'approve', 'repeat', 'approved')
    await flow(board, 'repeat', 'approve', 'again')
    await flow(board, 'repeat', 'done', 'exhausted')
    await start(board, 'approve')
    run = board.factory.workflow_runs['run']
    first = run['activations'][-1]['id']
    with pytest.raises(ValueError, match='boolean'):
        await action(board, 'factory_workflow_decide', run_id='run', activation_id=first, approved='true')
    await action(board, 'factory_workflow_decide', run_id='run', activation_id=first, approved=True)
    await drain()
    run = board.factory.workflow_runs['run']
    assert run['state'] == 'waiting' and run['activations'][-1]['id'] != first
    with pytest.raises(ValueError, match='activation changed'):
        await action(board, 'factory_workflow_decide', run_id='run', activation_id=first, approved=True)
    await action(board, 'factory_workflow_decide', run_id='run', activation_id=run['activations'][-1]['id'], approved=True)
    await drain()
    assert board.factory.workflow_runs['run']['state'] == 'completed'


async def test_repeat_and_global_cap_are_bounded(board):
    await node(board, 'prompt')
    await node(board, 'repeat', 'retry', limit=5)
    await node(board, 'done', 'output')
    await flow(board, 'prompt', 'repeat')
    await flow(board, 'repeat', 'prompt', 'again')
    await flow(board, 'repeat', 'done', 'exhausted')
    run = await start(board, 'prompt', max_activations=3)
    assert run['state'] == 'blocked' and len(run['activations']) == 3
    assert 'limit' in run['error']


async def test_delay_can_be_paused_and_stopped_without_waiting(board):
    await node(board, 'delay', 'delay', seconds=60)
    await flow(board, 'delay', 'build')
    await start(board, 'delay')
    await action(board, 'factory_workflow_control', run_id='run', command='pause')
    await drain()
    assert not board.calls
    await action(board, 'factory_workflow_control', run_id='run', command='stop')
    await drain()
    assert not board.calls and board.factory.workflow_runs['run']['state'] == 'stopped'


async def test_zero_delay_and_literal_prompt(board):
    await node(board, 'prompt', prompt='Incoming: {{input}}; {{unknown}}')
    await node(board, 'delay', 'delay', seconds=0)
    await node(board, 'done', 'output')
    await flow(board, 'prompt', 'delay')
    await flow(board, 'delay', 'done')
    run = await start(board, 'prompt', text='$(not executed)')
    assert run['output'] == 'Incoming: $(not executed); {{unknown}}'
    assert run['state'] == 'completed'


@pytest.mark.parametrize('case', ['truncated', 'failed', 'uncertain', 'unknown'])
async def test_bad_child_results_never_advance(board, case):
    await flow(board, 'build', 'review')
    await start(board)
    if case == 'truncated':
        await finish(board, result_truncated=True)
    else:
        await finish(board, state=case)
    assert len(board.calls) == 1
    assert board.factory.workflow_runs['run']['state'] in ('blocked', 'uncertain')


async def test_wrong_target_and_out_of_order_receipts_ignored(board):
    await flow(board, 'build', 'review')
    run = await start(board)
    message = board.calls[0][2]
    board.factory.receipt(dict(id=message, target='review', state='completed', result='wrong'))
    board.factory.receipt(dict(id=message, target='build', state='running', result=''))
    board.factory.receipt(dict(id=message, target='build', state='queued', result=''))
    await drain()
    assert run['activations'][0]['state'] == 'running' and len(board.calls) == 1


@pytest.mark.parametrize('change', ['generation', 'token', 'missing', 'native'])
async def test_frozen_terminal_identity_rechecked_before_successor(board, change):
    await flow(board, 'build', 'review')
    await start(board)
    if change == 'generation':
        board.nodes['review'].launch_generation += 1
    elif change == 'token':
        board.nodes['review'].bridge_token = 'replacement'
    elif change == 'missing':
        del board.nodes['review']
    else:
        board.nodes['review'].profile = 'native'
    await finish(board)
    assert len(board.calls) == 1
    assert board.factory.workflow_runs['run']['state'] == 'blocked'


async def test_semantic_edits_rejected_but_layout_allowed(board):
    await node(board, 'done', 'output')
    await flow(board, 'build', 'done')
    await start(board)
    revision = board.factory.revision
    await action(board, 'factory_update', node='done', layout={'x': 999})
    assert board.factory.revision == revision
    for payload in [dict(action='factory_update', node='done', title='changed'), dict(action='factory_delete', node='done'), dict(action='factory_create', id='new')]:
        with pytest.raises(ValueError, match='active workflow'):
            await action(board, **payload)
    assert board.factory.nodes['done']['title'] == 'done'
    assert 'new' not in board.factory.nodes


async def test_restart_preserves_ownership_and_never_replays(board):
    await flow(board, 'build', 'review')
    await start(board)
    saved = json.loads((board.workspace() / '.dream/factory.json').read_text())
    assert all(len(value) == 64 for value in saved['workflow_runs'][0]['terminal_identities'].values())
    assert 'bridge_token' not in json.dumps(saved) and 'address' not in json.dumps(saved)
    restored = Board(board.workspace())
    try:
        assert restored.factory.workflow_runs['run']['state'] == 'uncertain'
        assert restored.factory.owns_receipt(board.calls[0][2])
        await start(restored)
        assert not restored.calls
        with pytest.raises(ValueError, match='paused'):
            await action(restored, 'factory_workflow_control', run_id='run', command='resume')
        await action(restored, 'factory_workflow_control', run_id='run', command='stop')
    finally:
        await restored.factory.shutdown()


async def test_disk_failure_before_send_never_delivers(board, monkeypatch):
    await node(board, 'done', 'output')
    await flow(board, 'build', 'done')
    original = board.factory._save
    saves = 0
    def save():
        nonlocal saves
        saves += 1
        if saves > 1:
            raise OSError('disk full')
        original()
    monkeypatch.setattr(board.factory, '_save', save)
    await start(board)
    assert not board.calls and board.factory.storage_error
    assert board.factory.workflow_runs['run']['state'] == 'uncertain'


async def test_disk_failure_after_completion_never_dispatches_next(board, monkeypatch):
    await flow(board, 'build', 'review')
    await start(board)
    def fail():
        raise OSError('disk full')
    monkeypatch.setattr(board.factory, '_save', fail)
    await finish(board)
    assert len(board.calls) == 1 and board.factory.storage_error


async def test_unknown_send_exception_and_cancel_do_not_retry(board, monkeypatch):
    await flow(board, 'build', 'review')
    async def failed(*args, **kwargs):
        raise OSError('response lost')
    monkeypatch.setattr(board, 'send', failed)
    run = await start(board)
    assert run['state'] == 'uncertain'
    await start(board)
    assert len(run['activations']) == 1


async def test_close_terminal_blocks_workflow_without_preventing_close(board):
    await flow(board, 'build', 'review')
    await start(board)
    board.factory.terminal_removed('review')
    del board.nodes['review']
    await finish(board)
    assert len(board.calls) == 1 and board.factory.workflow_runs['run']['state'] == 'blocked'


async def test_explicit_task_runner_and_original_request_survive_review_feedback(board):
    await node(board, 'task', 'task', prompt='Address {{input}}', runner='build')
    await node(board, 'repeat', 'retry', limit=1)
    await node(board, 'done', 'output')
    await flow(board, 'task', 'repeat')
    await flow(board, 'repeat', 'task', 'again')
    await flow(board, 'repeat', 'done', 'exhausted')
    await start(board, 'task', text='Original requirement')
    await finish(board, 'Please fix this issue')
    assert len(board.calls) == 2
    assert 'Original requirement' in board.calls[-1][1] and 'Please fix this issue' in board.calls[-1][1]


async def test_completed_receipt_with_error_cannot_advance(board):
    await flow(board, 'build', 'review')
    await start(board)
    terminal, _, message = board.calls[-1]
    board.factory.receipt(dict(id=message, target=terminal, state='completed', result='pass', error='Test failed'))
    await drain()
    assert len(board.calls) == 1 and board.factory.workflow_runs['run']['state'] == 'blocked'


async def test_replacement_terminal_does_not_inherit_old_source_reservation(board):
    await start(board)
    await action(board, 'factory_workflow_control', run_id='run', command='stop')
    assert board.factory.reserves_terminal('build')
    board.nodes['build'].launch_generation += 1
    assert not board.factory.reserves_terminal('build')


async def test_cancellation_after_durable_intent_is_uncertain_and_never_replays(board, monkeypatch):
    started = asyncio.Event()
    async def hanging(target, prompt, message_id):
        board.calls.append((target, prompt, message_id))
        started.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(board, 'send', hanging)
    await start(board)
    await started.wait()
    board.factory.runtime.worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await board.factory.runtime.worker
    run = board.factory.workflow_runs['run']
    assert run['state'] == 'uncertain'
    assert run['activations'][0]['state'] == 'uncertain'
    await start(board)
    assert len(board.calls) == 1


async def test_shutdown_cancels_delay_and_restored_run_requires_review(board):
    await node(board, 'delay', 'delay', seconds=60)
    await flow(board, 'delay', 'build')
    await start(board, 'delay')
    await board.factory.shutdown()
    restored = Board(board.workspace())
    try:
        assert restored.factory.workflow_runs['run']['state'] == 'uncertain'
        await drain()
        assert not restored.calls and not board.calls
    finally:
        await restored.factory.shutdown()


async def test_native_and_unready_terminal_start_rejected_without_intent(board):
    board.nodes['build'].profile = 'native'
    with pytest.raises(ValueError, match='Native CLI'):
        await start(board)
    board.nodes['build'].profile = 'dream'
    board.nodes['build'].state = 'exited'
    with pytest.raises(ValueError, match='not ready'):
        await start(board)
    assert not board.calls and not board.factory.workflow_runs


async def test_single_active_workflow_rejects_second_run(board):
    await start(board)
    with pytest.raises(ValueError, match='active workflow'):
        await start(board, key='second')
    assert len(board.factory.workflow_runs) == 1 and len(board.calls) == 1


async def test_stopped_inflight_terminal_cannot_be_reused_until_final_receipt(board):
    await start(board)
    await action(board, 'factory_workflow_control', run_id='run', command='stop')
    with pytest.raises(ValueError, match='still has work'):
        await start(board, key='second')
    assert len(board.calls) == 1
    await finish(board)
    await start(board, key='second')
    assert len(board.calls) == 2


async def test_stopped_inflight_does_not_block_unrelated_terminal_workflow(board):
    await start(board)
    await action(board, 'factory_workflow_control', run_id='run', command='stop')
    await start(board, 'review', key='second')
    assert [call[0] for call in board.calls] == ['build', 'review']
