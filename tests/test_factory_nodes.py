"""Factory persistence and explicit dispatch boundaries, without models or PTYs."""
import asyncio
import json

import httpx
import pytest

from dream.gui.bus import EventBus
from dream.gui.deepsleep import DeepSleep, Node, layout
from dream.gui.server import StudioServer


@pytest.fixture
def board(tmp_path, monkeypatch):
    # These are state-machine tests; keep the child request deterministic and
    # avoid depending on this environment's asyncio default-executor wakeups.
    async def inline_thread(function, *args, **kwargs):
        await asyncio.sleep(0)
        return function(*args, **kwargs)
    monkeypatch.setattr(asyncio, 'to_thread', inline_thread)
    calls = []
    def request(base, token, payload):
        calls.append(payload)
        return dict(payload, state='queued', result='', error='')
    board = DeepSleep(lambda: tmp_path, lambda: 'http://127.0.0.1:1', child_request=request)
    board.calls = calls
    board.nodes['terminal'] = Node('terminal', 'codex', '', 'Builder', layout({}), state='ready', address=('http://127.0.0.1:1', 'fixture'))
    board.save()
    return board


async def act(board, data):
    data.setdefault('revision', board.factory.revision)
    return await board.action(data)


async def add(board, key='step', kind='task', prompt='Implement the acceptance criteria.'):
    await act(board, dict(action='factory_create', id=key, title=key, kind=kind, prompt=prompt))
    return board.factory.nodes[key]


async def link(board, source, target):
    return await act(board, dict(action='factory_link', source=source, target=target))


async def run(board, key='step', message='run1', target='terminal'):
    return await act(board, dict(action='factory_dispatch', node=key, target=target, message_id=message))


async def complete(board, key='run1', state='completed', result='Verified result'):
    await board._settle(board.nodes['terminal'], dict(board.receipts[key], state=state, result=result))


async def test_persistent_template_and_layout_do_not_launch_or_reset_approval(board):
    await act(board, dict(action='factory_template', template='software'))
    snap = board.snapshot()
    assert [n['title'] for n in snap['factory_nodes']] == ['Brief', 'Plan', 'Build', 'Test', 'Review', 'Approval', 'Deploy', 'Maintenance']
    assert len(snap['factory_links']) == 7 and not board.calls
    assert len({n['layout']['y'] for n in snap['factory_nodes']}) == 2
    assert snap['factory_nodes'][-1]['layout']['x'] > snap['factory_nodes'][-2]['layout']['x']
    assert 'explicit owner authorization' in snap['factory_nodes'][6]['prompt']
    assert 'next manual planning cycle' in snap['factory_nodes'][7]['prompt']
    restored = DeepSleep(board.workspace, board.base_url)
    assert restored.snapshot()['factory_nodes'] == snap['factory_nodes']
    assert len(restored.nodes) == 1 and restored.nodes['terminal'].state == 'exited'
    await add(board, 'approval', 'approval')
    await act(board, dict(action='factory_approve', node='approval', approved=True))
    revision = board.factory.revision
    await act(board, dict(action='factory_update', node='approval', layout={'x': 500}))
    assert board.factory.revision == revision
    assert next(n for n in board.snapshot()['factory_nodes'] if n['id'] == 'approval')['status'] == 'approved'


async def test_dispatch_receipt_retry_restart_and_uncertain_never_replays(board):
    await add(board)
    await link(board, 'step', 'terminal')
    await asyncio.gather(run(board), run(board))
    assert len(board.calls) == 1
    assert board.snapshot()['factory_nodes'][0]['status'] == 'queued'
    restored = DeepSleep(board.workspace, board.base_url, child_request=board._request)
    assert restored.snapshot()['factory_nodes'][0]['status'] == 'uncertain'
    await run(restored)
    assert len(board.calls) == 1
    with pytest.raises(ValueError, match='active or uncertain'):
        await run(restored, message='run2')
    await complete(board)
    restored = DeepSleep(board.workspace, board.base_url)
    assert restored.snapshot()['factory_nodes'][0]['last_run']['result'] == 'Verified result'
    await run(restored)
    assert len(board.calls) == 1


async def test_task_success_approval_and_revision_gate(board):
    await add(board, 'build')
    await add(board, 'review', 'approval')
    await add(board, 'deploy')
    for source, target in [('build','terminal'), ('build','review'), ('review','deploy'), ('deploy','terminal')]:
        await link(board, source, target)
    with pytest.raises(ValueError, match='preceding task'):
        await act(board, dict(action='factory_approve', node='review', approved=True))
    with pytest.raises(ValueError, match='Approve'):
        await run(board, 'deploy', 'deploy1')
    await run(board, 'build')
    await complete(board, state='failed')
    with pytest.raises(ValueError, match='preceding task'):
        await act(board, dict(action='factory_approve', node='review', approved=True))
    await run(board, 'build', 'build2')
    await complete(board, 'build2')
    await act(board, dict(action='factory_approve', node='review', approved=True))
    await run(board, 'deploy', 'deploy1')
    assert len(board.calls) == 3
    await act(board, dict(action='factory_update', node='build', prompt='Changed requirements'))
    assert next(n for n in board.snapshot()['factory_nodes'] if n['id']=='review')['status'] == 'waiting'
    assert next(n for n in board.snapshot()['factory_nodes'] if n['id']=='build')['status'] == 'stale'


async def test_predecessor_result_and_note_are_reference_context(board):
    await add(board, 'note', 'note', 'Respect the established API')
    await add(board, 'first')
    await add(board, 'second')
    for source, target in [('note','first'), ('first','terminal'), ('first','second'), ('second','terminal')]:
        await link(board, source, target)
    await run(board, 'first')
    assert 'Respect the established API' in board.calls[0]['prompt']
    await complete(board, result='All regression checks passed')
    await run(board, 'second', 'run2')
    assert 'All regression checks passed' in board.calls[1]['prompt']


@pytest.mark.parametrize('fields', [{'id':'../bad'}, {'prompt':'\0'}, {'kind':'execute'}, {'layout':{'x':float('nan')}}, {'title':'bad\nname'}])
async def test_malformed_creation_never_mutates(board, fields):
    before = board.factory.snapshot()
    with pytest.raises(ValueError):
        await act(board, dict(action='factory_create', **fields))
    assert board.factory.snapshot() == before


async def test_cycles_collisions_missing_native_and_removed_targets(board):
    await add(board, 'one')
    await add(board, 'two')
    with pytest.raises(ValueError, match='already exists'):
        await add(board, 'terminal')
    await link(board, 'one', 'two')
    with pytest.raises(ValueError, match='cycle'):
        await link(board, 'two', 'one')
    with pytest.raises(ValueError, match='identifier'):
        await link(board, 'one', '../bad')
    with pytest.raises(ValueError, match='target does not exist'):
        await link(board, 'one', 'missing')
    with pytest.raises(ValueError, match='Connect'):
        await run(board, 'one')
    await link(board, 'one', 'terminal')
    board.nodes['terminal'].profile = 'native'
    with pytest.raises(ValueError, match='manual input'):
        await run(board, 'one')
    board.nodes['terminal'].profile = 'dream'
    await act(board, dict(action='close', node='terminal'))
    assert not any(l['target']=='terminal' for l in board.factory.links.values())
    with pytest.raises(ValueError, match='Connect'):
        await run(board, 'one')
    assert not board.calls


async def test_atomic_rollback_and_no_dispatch_on_storage_failure(board, monkeypatch):
    await add(board)
    await link(board, 'step', 'terminal')
    before = board.factory.snapshot()
    def fail():
        raise OSError('fixture disk full')
    monkeypatch.setattr(board.factory, '_save', fail)
    with pytest.raises(OSError):
        await act(board, dict(action='factory_update', node='step', prompt='not saved'))
    assert board.factory.snapshot() == before
    with pytest.raises(OSError):
        await run(board)
    assert not board.calls and board.factory.snapshot() == before


async def test_unauthorized_route_cannot_create_or_dispatch(tmp_path):
    server = StudioServer(EventBus())
    server._session['workspace'] = str(tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1') as client:
        for action in ('factory_create', 'factory_dispatch', 'factory_approve'):
            response = await client.post('/api/deepsleep', json={'action':action})
            assert response.status_code == 401
    assert not (tmp_path / '.dream' / 'factory.json').exists()


async def test_other_window_cannot_overwrite_or_deliver_same_intent(board):
    await add(board)
    await link(board, 'step', 'terminal')
    second = DeepSleep(board.workspace, board.base_url, child_request=board._request)
    second.nodes['terminal'].state = 'ready'
    second.nodes['terminal'].address = board.nodes['terminal'].address
    await run(board)
    with pytest.raises(ValueError, match='another window'):
        await run(second)
    assert len(board.calls) == 1
    await run(second)
    assert len(board.calls) == 1
    third = DeepSleep(board.workspace, board.base_url)
    await act(board, dict(action='factory_update', node='step', title='New title'))
    with pytest.raises(ValueError, match='another window'):
        await act(third, dict(action='factory_update', node='step', title='Stale edit'))
    assert json.loads((board.workspace() / '.dream/factory.json').read_text())['nodes'][0]['title'] == 'New title'


async def test_stale_revision_cannot_approve_or_dispatch(board):
    await add(board, 'approval', 'approval')
    revision = board.factory.revision
    await act(board, dict(action='factory_update', node='approval', prompt='Changed review criteria'))
    with pytest.raises(ValueError, match='revision changed'):
        await board.action(dict(action='factory_approve', node='approval', approved=True, revision=revision))
    await add(board)
    await link(board, 'step', 'terminal')
    with pytest.raises(ValueError, match='revision changed'):
        await board.action(dict(action='factory_dispatch', node='step', target='terminal', message_id='stale', revision=revision))
    assert not board.calls


@pytest.mark.parametrize('change', ['reject', 'rerun'])
async def test_predecessor_rerun_and_rejected_approval_invalidate_descendants(board, change):
    await add(board, 'review')
    await add(board, 'approval', 'approval')
    await add(board, 'deploy')
    await add(board, 'maintenance')
    for source, target in [('review','terminal'), ('review','approval'), ('approval','deploy'), ('deploy','terminal'), ('deploy','maintenance'), ('maintenance','terminal')]:
        await link(board, source, target)
    await run(board, 'review')
    await complete(board)
    await act(board, dict(action='factory_approve', node='approval', approved=True))
    await run(board, 'deploy', 'deploy1')
    await complete(board, 'deploy1')
    if change == 'reject':
        await act(board, dict(action='factory_approve', node='approval', approved=False))
    else:
        await run(board, 'review', 'review2')
        await complete(board, 'review2', state='failed')
    with pytest.raises(ValueError, match='preceding task'):
        await run(board, 'maintenance', 'maintenance1')
    assert not any(r['id']=='maintenance1' for r in board.calls)


async def test_uncertain_resolution_preserves_tombstone_and_ignores_late_success(board):
    await add(board)
    await link(board, 'step', 'terminal')
    await run(board)
    board.factory.runs['run1']['state'] = 'uncertain'
    await act(board, dict(action='factory_resolve', node='step', message_id='run1', decision='interrupted'))
    await complete(board)
    assert board.factory.runs['run1']['state'] == 'interrupted'
    await run(board)
    assert len(board.calls) == 1
    await run(board, message='run2')
    assert len(board.calls) == 2


@pytest.mark.parametrize('content', ['{bad', '{"version":99}', 'x' * (2 * 1024 * 1024 + 1)])
async def test_corrupt_storage_is_preserved_and_refuses_mutation(board, content):
    path = board.workspace() / '.dream/factory.json'
    path.write_text(content)
    restored = DeepSleep(board.workspace, board.base_url)
    assert restored.factory.storage_error
    with pytest.raises(ValueError, match='storage'):
        await add(restored)
    assert path.read_text() == content


async def test_post_replace_directory_fsync_failure_never_delivers(board, monkeypatch):
    import os
    import stat
    await add(board)
    await link(board, 'step', 'terminal')
    original = os.fsync
    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError('fixture directory fsync failure')
        original(fd)
    monkeypatch.setattr(os, 'fsync', fail_directory)
    with pytest.raises(ValueError, match='durability'):
        await run(board)
    assert not board.calls and board.factory.storage_error
    with pytest.raises(ValueError, match='durability'):
        await run(board, message='run2')
    monkeypatch.setattr(os, 'fsync', original)
    restored = DeepSleep(board.workspace, board.base_url)
    assert restored.factory.runs['run1']['state'] == 'uncertain'
