"""Workflow ownership at the real terminal receipt and child-tool boundary."""
import asyncio
import copy
import json

import pytest

from dream.gui.deepsleep import DeepSleep, Node, layout


@pytest.fixture
async def board(tmp_path, monkeypatch):
    async def inline(function, *args, **kwargs):
        await asyncio.sleep(0)
        return function(*args, **kwargs)
    monkeypatch.setattr(asyncio, 'to_thread', inline)
    calls = []
    def request(base, token, payload):
        calls.append(copy.deepcopy(payload))
        return dict(payload, state='queued', result='', error='')
    board = DeepSleep(lambda: tmp_path, lambda: 'http://127.0.0.1:1', child_request=request)
    board.calls = calls
    for name in ('builder', 'reviewer', 'bypass'):
        board.nodes[name] = Node(name, 'codex', '', name, layout({}), state='ready',
                                 address=('http://127.0.0.1:1', 'fixture-' + name))
    yield board
    await board.stop()


async def answer(board, **changes):
    receipt = dict(id='first', source='owner', target='builder', root_id='first',
                   visited=[], hops=0, state='completed', result='Complete result', error='')
    receipt.update(changes)
    await board._settle(board.nodes['builder'], receipt)


async def test_owned_completion_cannot_use_any_legacy_outgoing_wire(board, monkeypatch):
    board._link('builder', 'reviewer', True)
    board._link('builder', 'bypass', True)
    monkeypatch.setattr(board.factory, 'owns_receipt', lambda key: key == 'first', raising=False)
    await answer(board)
    await answer(board)
    assert not board.calls
    assert set(board.receipts) == {'first'}


async def test_workflow_hook_sees_truncation_before_any_routing(board, monkeypatch):
    seen = []
    monkeypatch.setattr(board.factory, 'receipt', lambda value: seen.append(copy.deepcopy(value)), raising=False)
    await answer(board, result_truncated=True)
    assert seen and seen[-1]['result_truncated'] is True


async def test_invalid_factory_storage_blocks_legacy_auto_routing(board):
    board._link('builder', 'reviewer', True)
    board.factory.storage_error = 'Fixture storage requires review.'
    await answer(board)
    assert not board.calls
    assert board.receipts['first'].get('routing_error')


async def test_reserved_pair_blocks_fresh_root_child_send(board, monkeypatch):
    board._link('builder', 'reviewer', True)
    monkeypatch.setattr(board.factory, 'blocks_legacy_link',
                        lambda source, target=None: source == 'builder' and target == 'reviewer', raising=False)
    with pytest.raises(ValueError, match='workflow|Workflow'):
        await board.bridge(board.nodes['builder'].bridge_token,
                           {'operation': 'send', 'target': 'reviewer', 'prompt': 'Bypass gate'})
    assert not board.calls


async def test_owned_terminal_cannot_send_around_workflow_with_fresh_root(board, monkeypatch):
    board._link('builder', 'bypass', False)
    monkeypatch.setattr(board.factory, 'reserves_terminal', lambda source: source == 'builder', raising=False)
    with pytest.raises(ValueError, match='workflow|Workflow'):
        await board.bridge(board.nodes['builder'].bridge_token,
                           {'operation': 'send', 'target': 'bypass', 'prompt': 'Skip route'})
    assert not board.calls


async def test_interrupt_receipt_reaches_scheduler_without_forwarding(board, monkeypatch):
    seen = []
    monkeypatch.setattr(board.factory, 'receipt', lambda value: seen.append(copy.deepcopy(value)), raising=False)
    await board.send('builder', 'Owned task', message_id='first')
    await board._interrupt_receipts(board.nodes['builder'])
    assert seen[-1]['state'] == 'interrupted'
    assert seen[-1]['target'] == 'builder'


async def test_shutdown_invalidates_scheduler_before_closing_terminals(board, monkeypatch):
    events = []
    async def shutdown():
        events.append('scheduler')
    async def close(node):
        events.append(node.id)
    monkeypatch.setattr(board.factory, 'shutdown', shutdown, raising=False)
    monkeypatch.setattr(board, 'close', close)
    await board.stop()
    assert events[0] == 'scheduler'
    assert set(events[1:]) == set(board.nodes)


async def test_closed_board_refuses_dispatch_before_child_io(board):
    board._closed = True
    with pytest.raises(ValueError, match='clos'):
        await board.send('builder', 'Too late', message_id='after-close')
    assert not board.calls


async def wait_until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.002)


async def test_atomic_insert_persists_gate_and_explicit_restore_releases_pair(board):
    board._link('builder', 'reviewer', True)
    board.save()
    original = board._path().read_bytes()
    link = next(iter(board.links.values()))
    await board.action(dict(action='factory_insert', revision=board.factory.revision,
        edge_kind='terminal', link_id=link['id'], expected_source='builder', expected_target='reviewer',
        node=dict(id='human', kind='approval', title='Inspect before review', prompt='Check the result.')))
    assert board._path().read_bytes() == original
    saved = json.loads(board.factory._path().read_text())
    assert saved['wire_overrides'][0]['legacy_id'] == link['id']
    await answer(board)
    assert not board.calls
    restored = DeepSleep(board.workspace, board.base_url, child_request=board._request)
    for key, node in restored.nodes.items():
        node.state, node.address = 'ready', ('http://127.0.0.1:1', 'fixture-' + key)
    try:
        with pytest.raises(ValueError, match='workflow|Workflow'):
            await restored.send('reviewer', 'Bypass restored gate', source='builder')
        await restored.action(dict(action='factory_restore_wire', revision=restored.factory.revision,
                                   legacy_id=link['id']))
        await restored.send('reviewer', 'Explicitly restored connection', source='builder')
        assert len(board.calls) == 1
    finally:
        await restored.stop()


async def test_actual_receipts_wait_for_human_then_continue_once(board):
    board._link('builder', 'reviewer', True)
    board._link('builder', 'bypass', True)
    link = next(link for link in board.links.values() if link['target'] == 'reviewer')
    await board.action(dict(action='factory_insert', revision=board.factory.revision,
        edge_kind='terminal', link_id=link['id'], expected_source='builder', expected_target='reviewer',
        node=dict(id='human', kind='approval', title='Inspect', prompt='Continue?')))
    await board.action(dict(action='factory_workflow_start', revision=board.factory.revision,
                            run_id='human-run', start='builder', input='Build the small feature', max_activations=64))
    await wait_until(lambda: len(board.calls) == 1)
    receipt = dict(board.receipts[board.calls[0]['id']], state='completed', result='Built with evidence')
    await board._settle(board.nodes['builder'], receipt)
    await board._settle(board.nodes['builder'], receipt)
    await wait_until(lambda: board.factory.snapshot()['factory_workflow_runs'][0]['state'] == 'waiting')
    assert len(board.calls) == 1
    run = board.factory.snapshot()['factory_workflow_runs'][0]
    human = next(item for item in run['activations'] if item['vertex'] == 'human')
    await board.action(dict(action='factory_workflow_decide', revision=board.factory.revision,
        run_id='human-run', activation_id=human['id'], approved=True))
    await wait_until(lambda: len(board.calls) == 2)
    assert board.calls[1]['target'] == 'reviewer'
    assert not any(call['target'] == 'bypass' for call in board.calls)


async def test_stop_retains_inflight_routing_reservation_until_receipt(board):
    board._link('builder', 'bypass', False)
    await board.action(dict(action='factory_create', revision=board.factory.revision,
                           id='done', kind='output', title='Result'))
    await board.action(dict(action='factory_flow_link', revision=board.factory.revision,
                           source='builder', target='done', source_port='out'))
    await board.action(dict(action='factory_workflow_start', revision=board.factory.revision,
        run_id='stop-run', start='builder', input='Work still in flight', max_activations=64))
    await wait_until(lambda: len(board.calls) == 1)
    await board.action(dict(action='factory_workflow_control', revision=board.factory.revision,
                           run_id='stop-run', command='stop'))
    with pytest.raises(ValueError, match='workflow|Workflow'):
        await board.bridge(board.nodes['builder'].bridge_token,
                           {'operation': 'send', 'target': 'bypass', 'prompt': 'Skip after Stop'})
    receipt = dict(board.receipts[board.calls[0]['id']], state='completed', result='Finished after Stop')
    await board._settle(board.nodes['builder'], receipt)
    await wait_until(lambda: not board.factory.reserves_terminal('builder'))
    run = board.factory.snapshot()['factory_workflow_runs'][0]
    assert run['state'] == 'stopped'
    assert len(run['activations']) == 1 and len(board.calls) == 1
