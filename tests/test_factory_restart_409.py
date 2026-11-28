"""Explicit Factory replacement affects only the reviewed owned process."""
import asyncio
import signal

import httpx
import pytest

from dream.gui.deepsleep import DeepSleep
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer


class Process:
    def __init__(self):
        self.returncode = None
        self.signals = []
        self.release = asyncio.Event()
        self.release.set()

    def send_signal(self, value):
        self.signals.append(value)

    async def wait(self):
        await self.release.wait()
        self.returncode = 0
        return 0


@pytest.fixture
def board(tmp_path):
    launches = []
    async def launch(node):
        launches.append((node.id, node.workspace, node.profile, node.model))
        node.process, node.state = Process(), 'ready'
    value = DeepSleep(lambda: tmp_path, lambda: 'http://127.0.0.1:9', launcher=launch)
    node = value._node_config({'id': 'first', 'provider': 'anthropic', 'workspace': str(tmp_path)})
    node.state, node.process, node.launch_generation = 'ready', Process(), 7
    value.nodes[node.id] = node
    value.test_launches = launches
    return value


def replace(node='first', generation=7):
    return {'action': 'restart', 'node': node, 'replace': True, 'expected_generation': generation}


async def test_confirmed_replacement_preserves_node_repo_and_never_replays_input(board):
    node = board.nodes['first']
    old = node.process
    original = node.workspace, node.profile, node.model, node.layout
    node.input_pending = b'previous unsent prompt'
    node.output = 'previous terminal output'
    result = await board.action(replace())
    assert old.signals == [signal.SIGTERM]
    assert node.process is not old and node.state == 'ready'
    assert (node.workspace, node.profile, node.model, node.layout) == original
    assert node.input_pending == b'' and node.output == ''
    assert board.test_launches == [('first', *original[:3])]
    assert result['nodes'][0]['launch_generation'] > 7


async def test_legacy_restart_refuses_running_process(board):
    with pytest.raises(ValueError, match='already running'):
        await board.action({'action': 'restart', 'node': 'first'})
    assert board.nodes['first'].process.signals == [] and not board.test_launches


@pytest.mark.parametrize('generation', [None, True, '7', -1, 6, 8])
async def test_stale_or_malformed_generation_never_stops_process(board, generation):
    with pytest.raises(ValueError, match='generation|changed'):
        await board.action(replace(generation=generation))
    assert board.nodes['first'].process.signals == [] and not board.test_launches


async def test_two_replacements_and_close_cannot_race(board):
    node = board.nodes['first']
    old = node.process
    old.release.clear()
    first = asyncio.create_task(board.action(replace()))
    while not old.signals:
        await asyncio.sleep(0)
    try:
        with pytest.raises(ValueError, match='operation|busy'):
            await board.action(replace())
        with pytest.raises(ValueError, match='operation|busy'):
            await board.action({'action': 'close', 'node': 'first'})
        assert old.signals == [signal.SIGTERM] and not board.test_launches
    finally:
        old.release.set()
        await first
    assert len(board.test_launches) == 1
    with pytest.raises(ValueError, match='changed'):
        await board.action(replace())


@pytest.mark.parametrize('state', ['running', 'waiting', 'paused', 'uncertain'])
async def test_workflow_ownership_refuses_replacement(board, state):
    board.factory.workflow_runs['run'] = {'state': state, 'terminal_identities': {'first': 'fixture'}}
    with pytest.raises(ValueError, match='workflow'):
        await board.action(replace())
    assert board.nodes['first'].process.signals == [] and not board.test_launches


async def test_unauthorized_http_replacement_does_not_reach_process(board):
    server = StudioServer(EventBus())
    server._deepsleep = board
    server._board = lambda: board
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1') as client:
        response = await client.post('/api/deepsleep', json=replace())
    assert response.status_code == 401
    assert board.nodes['first'].process.signals == [] and not board.test_launches


async def test_legacy_restart_still_starts_exited_node(board):
    node = board.nodes['first']
    old = node.process
    old.returncode, node.state = 0, 'exited'
    await board.action({'action': 'restart', 'node': node.id})
    assert not old.signals and node.process is not old
    assert len(board.test_launches) == 1


async def test_other_repository_process_is_untouched(board, tmp_path):
    other_root = tmp_path / 'other'
    other_root.mkdir()
    node = board._node_config({'id': 'second', 'provider': 'codex', 'workspace': str(other_root)})
    node.state, node.process = 'ready', Process()
    board.nodes[node.id] = node
    old = node.process
    await board.action(replace())
    assert node.process is old and not old.signals
    assert node.workspace == str(other_root)
    assert [row[0] for row in board.test_launches] == ['first']


async def test_soft_stop_timeout_never_force_kills_or_starts_replacement(board):
    node = board.nodes['first']
    old = node.process
    async def timeout():
        raise asyncio.TimeoutError
    old.wait = timeout
    with pytest.raises(ValueError, match='not stopped'):
        await board.action(replace())
    assert old.signals == [signal.SIGTERM]
    assert node.process is old and node.state == 'stopping'
    assert not board.test_launches


async def test_cancelled_replacement_finishes_owned_cleanup_without_starting_new_process(board):
    node = board.nodes['first']
    old = node.process
    old.release.clear()
    task = asyncio.create_task(board.action(replace()))
    while not old.signals:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not board.test_launches
    old.release.set()
    await node.close_task
    assert node.state == 'exited' and not board.test_launches
    assert old.signals == [signal.SIGTERM]


@pytest.mark.parametrize('value', [1, 'true', [], None])
async def test_replace_confirmation_requires_boolean(board, value):
    with pytest.raises(ValueError, match='explicitly confirmed'):
        await board.action({**replace(), 'replace': value})
    assert board.nodes['first'].process.signals == []


async def test_manual_workflow_step_requires_resolution(board):
    board.factory.runs['step'] = {'state': 'running', 'target': 'first'}
    with pytest.raises(ValueError, match='workflow step'):
        await board.action(replace())
    assert board.nodes['first'].process.signals == []


async def test_exited_restart_does_not_abandon_active_workflow(board):
    node = board.nodes['first']
    node.state, node.process.returncode = 'exited', 0
    board.factory.workflow_runs['run'] = {'state': 'uncertain', 'terminal_identities': {'first': 'fixture'}}
    with pytest.raises(ValueError, match='workflow'):
        await board.action({'action': 'restart', 'node': node.id})
    assert not board.test_launches


async def test_authorized_http_generation_contract(board):
    server = StudioServer(EventBus())
    server._deepsleep = board
    server._board = lambda: board
    headers = {'X-Dream-Token': server.token}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1') as client:
        first = await client.post('/api/deepsleep', json=replace(), headers=headers)
        assert first.status_code == 200
        generation = first.json()['nodes'][0]['launch_generation']
        assert generation > 7
        again = await client.post('/api/deepsleep', json=replace(), headers=headers)
        assert again.status_code == 400 and 'generation changed' in again.text
    assert len(board.test_launches) == 1
