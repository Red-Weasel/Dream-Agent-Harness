"""Atomic graph edits and bounded Factory v2 persistence."""
import asyncio
import copy
import json

import pytest

from test_factory_workflow_runtime import Board, action, board, drain, flow, node, start


async def test_insert_terminal_wire_is_one_atomic_save_and_explicit_restore(board, monkeypatch):
    board.links['wire'] = dict(id='wire', source='build', target='review', auto_forward=True)
    original = board.factory._save
    saves = []
    def save():
        saves.append(copy.deepcopy(board.factory.snapshot()))
        original()
    monkeypatch.setattr(board.factory, '_save', save)
    await action(board, 'factory_insert', edge_kind='terminal', link_id='wire', expected_source='build', expected_target='review', node=dict(id='inserted', title='Transform', kind='prompt', prompt='Review {{input}}'))
    assert len(saves) == 1
    assert len(board.factory.flow_links) == 2
    assert board.factory.blocks_legacy_link('build', 'review')
    assert board.links['wire']['auto_forward'] is True
    saved = json.loads((board.workspace() / '.dream/factory.json').read_text())
    assert saved['version'] == 2 and len(saved['wire_overrides']) == 1
    restored = Board(board.workspace())
    try:
        assert restored.factory.blocks_legacy_link(board.links['wire'])
        assert len(restored.factory.flow_links) == 2
    finally:
        await restored.factory.shutdown()
    await action(board, 'factory_restore_wire', legacy_id='wire')
    assert not board.factory.blocks_legacy_link('build', 'review')
    assert not board.factory.flow_links and 'inserted' in board.factory.nodes


async def test_deleting_inserted_node_never_silently_restores_legacy_wire(board):
    board.links['wire'] = dict(id='wire', source='build', target='review')
    await action(board, 'factory_insert', edge_kind='terminal', link_id='wire', expected_source='build', expected_target='review', node=dict(id='inserted', kind='prompt'))
    await action(board, 'factory_delete', node='inserted')
    assert board.factory.blocks_legacy_link('build', 'review')
    assert not board.factory.flow_links
    await action(board, 'factory_restore_wire', legacy_id='wire')
    assert not board.factory.blocks_legacy_link('build', 'review')


async def test_flow_insertion_in_reserved_chain_preserves_atomic_ownership(board):
    board.links['wire'] = dict(id='wire', source='build', target='review')
    await action(board, 'factory_insert', edge_kind='terminal', link_id='wire', expected_source='build', expected_target='review', node=dict(id='first', kind='prompt'))
    outgoing = next(link for link in board.factory.flow_links.values() if link['source'] == 'first')
    await action(board, 'factory_insert', edge_kind='flow', link_id=outgoing['id'], expected_source='first', expected_target='review', node=dict(id='second', kind='approval'))
    override = board.factory.wire_overrides['wire']
    assert len(override['flow_ids']) == 3
    assert set(override['flow_ids']) == set(board.factory.flow_links)
    assert any(link['source'] == 'second' and link['source_port'] == 'approved' for link in board.factory.flow_links.values())
    await action(board, 'factory_restore_wire', legacy_id='wire')
    assert not board.factory.flow_links
    assert set(board.factory.nodes) == {'first', 'second'}


@pytest.mark.parametrize('failure', ['stale_endpoint', 'save', 'cas', 'invalid_node'])
async def test_insert_failure_never_leaves_partial_graph_or_override(board, monkeypatch, failure):
    board.links['wire'] = dict(id='wire', source='build', target='review')
    await node(board, 'existing')
    before = board.factory.snapshot()
    args = dict(edge_kind='terminal', link_id='wire', expected_source='build', expected_target='review', node=dict(id='inserted', kind='prompt'))
    if failure == 'stale_endpoint':
        args['expected_target'] = 'different'
    elif failure == 'invalid_node':
        args['node']['kind'] = 'note'
    elif failure == 'save':
        def fail():
            raise OSError('disk full')
        monkeypatch.setattr(board.factory, '_save', fail)
    else:
        path = board.workspace() / '.dream/factory.json'
        raw = json.loads(path.read_text())
        raw['revision'] += 1
        path.write_text(json.dumps(raw))
    with pytest.raises((ValueError, OSError)):
        await action(board, 'factory_insert', **args)
    assert 'inserted' not in board.factory.nodes
    assert not board.factory.wire_overrides and not board.factory.flow_links
    if failure != 'cas':
        assert board.factory.snapshot() == before


async def test_ports_cycles_and_fanout_rejected_atomically(board):
    await node(board, 'a')
    await node(board, 'b')
    await node(board, 'note', 'note')
    await node(board, 'done', 'output')
    await flow(board, 'a', 'b')
    before = board.factory.snapshot()
    for source, target, port in [('b', 'a', 'out'), ('a', 'build', 'out'), ('a', 'b', 'false'), ('note', 'a', 'out'), ('b', 'note', 'out'), ('done', 'a', 'out')]:
        with pytest.raises(ValueError):
            await flow(board, source, target, port)
        assert board.factory.snapshot() == before
    with pytest.raises(ValueError, match='unsupported output'):
        await action(board, 'factory_update', node='a', kind='output')


@pytest.mark.parametrize('kind,config', [('route', {'operator':'eval'}), ('route', {'operator':'json_equals','value':float('nan')}), ('retry', {'limit':True}), ('retry', {'limit':6}), ('delay', {'seconds':61}), ('delay', {'seconds':-1}), ('delay', {'seconds':float('inf')}), ('prompt', {'code':'import os'}), ('task', {'runner':'../bad'})])
async def test_operation_config_validation_is_strict(board, kind, config):
    before = board.factory.snapshot()
    with pytest.raises(ValueError):
        await action(board, 'factory_create', id='bad', kind=kind, config=config)
    assert board.factory.snapshot() == before


async def test_old_v1_manual_records_migrate_without_inventing_execution(board):
    await node(board, 'task', 'task')
    await action(board, 'factory_link', source='task', target='build')
    path = board.workspace() / '.dream/factory.json'
    saved = json.loads(path.read_text())
    saved['version'] = 1
    for key in ('workflow_runs', 'wire_overrides'):
        saved.pop(key)
    saved['nodes'][0].pop('config')
    for link in saved['links']:
        link.pop('kind')
    saved['runs'] = [dict(id='manual', node='task', target='build', revision=saved['revision'], state='completed', result='Old evidence', error='')]
    path.write_text(json.dumps(saved))
    restored = Board(board.workspace())
    try:
        assert restored.factory.runs['manual']['result'] == 'Old evidence'
        assert not restored.factory.workflow_runs and not restored.calls
        await action(restored, 'factory_update', node='task', layout={'x': 500})
        upgraded = json.loads(path.read_text())
        assert upgraded['version'] == 2 and upgraded['links'][0]['kind'] == 'runner'
        assert set(restored.factory.snapshot()['factory_links'][0]) == {'id', 'source', 'target'}
    finally:
        await restored.factory.shutdown()


async def test_atomic_working_template_validates_terminals_and_does_not_start(board):
    board.nodes['build'].state = 'exited'
    await action(board, 'factory_template', template='build-review', builder='build', reviewer='review')
    assert len(board.factory.nodes) == 9 and len(board.factory.flow_links) == 15
    assert not board.calls and not board.factory.workflow_runs
    titles = {n['title']: n for n in board.factory.nodes.values()}
    assert titles['Build']['config']['runner'] == 'build'
    assert titles['Review']['config']['runner'] == 'review'
    assert titles['Test decision']['kind'] == 'route'
    assert 'decision pass or changes' in titles['Tests']['prompt']
    before = board.factory.snapshot()
    board.nodes['review'].profile = 'native'
    with pytest.raises(ValueError, match='Dream Workflow'):
        await action(board, 'factory_template', template='build-review', builder='build', reviewer='review')
    assert board.factory.snapshot() == before


async def test_history_limit_refuses_without_eviction_or_send(board):
    await node(board, 'done', 'output')
    for index in range(32):
        await start(board, 'done', key=f'run{index}')
    with pytest.raises(ValueError, match='history limit'):
        await start(board, 'done', key='overflow')
    assert len(board.factory.workflow_runs) == 32 and not board.calls


async def test_competing_window_cannot_start_same_work_twice(board):
    await node(board, 'done', 'output')
    await flow(board, 'build', 'done')
    second = Board(board.workspace())
    try:
        await start(board)
        with pytest.raises(ValueError, match='another window'):
            await start(second)
        assert len(board.calls) == 1 and not second.calls
        assert second.factory.storage_error
    finally:
        await second.factory.shutdown()


async def test_historical_snapshot_preserves_exact_operation_after_edit(board):
    await node(board, 'prompt', prompt='Original {{input}}')
    await node(board, 'done', 'output')
    await flow(board, 'prompt', 'done')
    await start(board, 'prompt')
    graph = copy.deepcopy(board.factory.workflow_runs['run']['graph_snapshot'])
    await action(board, 'factory_update', node='prompt', title='Renamed', prompt='Different')
    assert board.factory.workflow_runs['run']['graph_snapshot'] == graph
    restored = Board(board.workspace())
    try:
        assert restored.factory.workflow_runs['run']['graph_snapshot'] == graph
    finally:
        await restored.factory.shutdown()


@pytest.mark.parametrize('field,value', [('limit', True), ('limit', 65), ('input', 42), ('input', '\0')])
async def test_malformed_start_never_saves_or_sends(board, field, value):
    await node(board, 'done', 'output')
    kwargs = {'max_activations': value} if field == 'limit' else {'text': value}
    with pytest.raises(ValueError):
        await start(board, 'done', **kwargs)
    assert not board.factory.workflow_runs and not board.calls


async def test_manual_task_can_use_explicit_config_runner_without_legacy_edge(board, monkeypatch):
    await node(board, 'task', 'task', runner='build')
    async def manual_send(target, prompt, message_id):
        assert board.factory.runs[message_id]['state'] == 'sending'
        return dict(id=message_id, target=target, state='queued', result='', error='')
    monkeypatch.setattr(board, 'send', manual_send)
    await action(board, 'factory_dispatch', node='task', target='build', message_id='manual')
    assert board.factory.runs['manual']['state'] == 'queued'
    assert not board.factory.flow_links and not board.factory.links


async def test_frozen_history_size_overflow_refuses_start_without_truncation(board, monkeypatch):
    import dream.gui.factory_nodes as domain
    await node(board, 'done', 'output')
    path = board.workspace() / '.dream/factory.json'
    original = path.read_bytes()
    monkeypatch.setattr(domain, 'LIMIT', len(original) + 1)
    with pytest.raises(ValueError, match='storage limit'):
        await start(board, 'done')
    assert path.read_bytes() == original
    assert not board.factory.workflow_runs and not board.calls
