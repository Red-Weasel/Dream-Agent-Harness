"""Repository isolation at Factory's real launch, HTTP and messaging boundaries.

No provider CLI, model, SSH connection or live child is started.
"""
import asyncio
import json
import stat
from types import SimpleNamespace

import httpx
import pytest

from dream.gui import deepsleep as ds
from dream.gui.bus import EventBus
from dream.gui.factory_runtime import identity
from dream.gui.server import StudioServer


@pytest.fixture
def repos(tmp_path):
    values = [tmp_path / name for name in ('alpha', 'beta', 'gamma ')]
    for index, path in enumerate(values):
        path.mkdir()
        (path / f'only-{index}.txt').write_text(str(index))
    return values


@pytest.fixture
def inline(monkeypatch):
    async def run(fn, *args, **kwargs):
        await asyncio.sleep(0)
        return fn(*args, **kwargs)
    monkeypatch.setattr(asyncio, 'to_thread', run)
    monkeypatch.setattr('dream.gui.server.run_in_threadpool', run)


def ready(board, key, workspace, provider='anthropic'):
    node = board._node_config(dict(id=key, provider=provider, workspace=str(workspace)))
    node.state, node.address = 'ready', ('http://127.0.0.1:9', 'private-' + key)
    board.nodes[key] = node
    return node


@pytest.mark.parametrize('profile', ['dream', 'native'])
async def test_three_launches_keep_distinct_cwds_and_trailing_space(repos, monkeypatch, profile):
    current = [repos[0]]
    board = ds.DeepSleep(lambda: current[0], lambda: 'http://127.0.0.1:9')
    launches, native = [], []
    async def spawn(*argv, **kwargs):
        launches.append((argv, kwargs))
        raise ValueError('Fixture records launch without starting a process')
    def native_launch(provider, model, effort, workspace, **kwargs):
        native.append((provider, workspace))
        return ['fixture-cli'], {}
    async def compat(argv, env):
        return argv
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    monkeypatch.setattr(ds, 'native_launch', native_launch)
    monkeypatch.setattr(ds, 'compatible_codex_argv', compat)
    monkeypatch.setattr(ds, 'login_supervised_command', lambda argv: argv)
    for index, path in enumerate(repos):
        await board.create(dict(id=f'n{index}', provider='codex' if index == 2 else 'anthropic',
                                profile=profile, workspace=str(path)))
    assert [call[1]['cwd'] for call in launches] == repos
    assert str(launches[2][1]['cwd']).endswith(' ')
    if profile == 'dream':
        assert [argv[argv.index('--workspace') + 1] for argv, _ in launches] == list(map(str, repos))
    else:
        assert [value[1] for value in native] == repos
    current[0] = repos[1]
    assert board.snapshot()['default_workspace'] == str(repos[1])
    assert [node['workspace'] for node in board.snapshot()['nodes']] == list(map(str, repos))
    saved = json.loads((repos[0] / '.dream/deepsleep.json').read_text())
    assert saved['version'] == 3 and 'private-' not in json.dumps(saved)
    assert not (repos[1] / '.dream/deepsleep.json').exists()


async def test_parent_switch_preserves_nodes_files_uploads_and_new_default(repos, inline):
    current = [repos[0]]
    server = StudioServer(EventBus(), session=lambda: {'workspace': str(current[0]), 'session_id': 'main'})
    board = server._board()
    nodes = [ready(board, f'n{i}', repo) for i, repo in enumerate(repos)]
    async def launcher(n):
        n.state = 'ready'
    board._launcher = launcher
    current[0] = repos[1]
    server.reset_project_view()
    assert server._board() is board and list(board.nodes.values()) == nodes
    headers = {'x-dream-token': server.token}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1') as client:
        assert (await client.post('/api/deepsleep/files', json={'node': 'n0'})).status_code == 401
        assert (await client.post('/api/deepsleep/upload?node=n0&name=x', content=b'x')).status_code == 401
        for index, repo in enumerate(repos):
            listing = await client.post('/api/deepsleep/files', headers=headers, json={'node': f'n{index}'})
            assert listing.status_code == 200
            assert [row['name'] for row in listing.json()['entries']] == [f'only-{index}.txt']
            uploaded = await client.post(f'/api/deepsleep/upload?node=n{index}&name=note.txt', headers=headers, content=b'private')
            assert uploaded.status_code == 200 and uploaded.json()['workspace'] == str(repo)
            assert (repo / uploaded.json()['path']).read_bytes() == b'private'
        created = await client.post('/api/deepsleep', headers=headers, json={'action': 'create', 'id': 'new', 'provider': 'codex'})
        assert created.status_code == 200 and board.nodes['new'].workspace == str(repos[1])
        invalid = await client.post('/api/deepsleep', headers=headers, json={'action': 'create', 'provider': 'codex', 'workspace': ''})
        assert invalid.status_code == 400


async def test_upload_generation_change_during_body_keeps_file_out_of_replacement(repos, monkeypatch, inline):
    server = StudioServer(EventBus(), session={'workspace': str(repos[0])})
    board = server._board()
    node = ready(board, 'n', repos[1])
    async def receive(request):
        node.launch_generation += 1
        return 'reference.txt', b'not saved'
    monkeypatch.setattr('dream.gui.uploads.receive_file', receive)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1') as client:
        response = await client.post('/api/deepsleep/upload?node=n', headers={'x-dream-token': server.token}, content=b'x')
    assert response.status_code == 409
    assert not (repos[0] / 'uploads').exists() and not (repos[1] / 'uploads').exists()


async def test_stop_one_leaves_two_other_repositories_ready(repos):
    board = ds.DeepSleep(lambda: repos[0], lambda: '')
    nodes = [ready(board, f'n{i}', path) for i, path in enumerate(repos)]
    class Process:
        returncode = None
        def send_signal(self, signal):
            self.returncode = 0
        async def wait(self):
            return self.returncode
    for node in nodes:
        node.process = Process()
    await board.close(nodes[0])
    assert nodes[0].state == 'exited'
    assert all(node.state == 'ready' and node.process.returncode is None for node in nodes[1:])
    # A shell cd affects only that shell; the bound roots are never read from PTY output.
    nodes[1].output = 'cd ' + str(repos[2])
    assert board.node_workspace(nodes[1]) == repos[1]


@pytest.mark.parametrize('version', [1, 2])
def test_legacy_migration_private_backup_and_missing_repo_does_not_erase_peers(repos, version):
    storage = repos[0] / '.dream'
    storage.mkdir()
    legacy = {'version': version, 'nodes': [{'id': 'old', 'provider': 'codex'}], 'links': []}
    path = storage / 'deepsleep.json'
    path.write_text(json.dumps(legacy))
    board = ds.DeepSleep(lambda: repos[0], lambda: '')
    assert board.nodes['old'].workspace == str(repos[0])
    ready(board, 'missing', repos[1])
    board.save()
    backup = storage / f'deepsleep.v{version}.backup.json'
    assert json.loads(backup.read_text()) == legacy and stat.S_IMODE(backup.stat().st_mode) == 0o600
    (repos[1] / 'only-1.txt').unlink()
    repos[1].rmdir()
    restored = ds.DeepSleep(lambda: repos[0], lambda: '')
    assert set(restored.nodes) == {'old', 'missing'}
    assert restored.nodes['missing'].state == 'failed' and 'unavailable' in restored.nodes['missing'].error
    assert restored.nodes['old'].state == 'exited'
    restored.save()
    assert len(json.loads(path.read_text())['nodes']) == 2


def test_replaced_repo_and_symlink_never_retarget(repos):
    board = ds.DeepSleep(lambda: repos[0], lambda: '')
    node = ready(board, 'node', repos[1])
    with pytest.raises(ValueError, match='cannot change'):
        node.workspace = str(repos[2])
    original = repos[1].with_name('original')
    repos[1].rename(original)
    repos[1].symlink_to(repos[2], target_is_directory=True)
    with pytest.raises(ValueError, match='symlink'):
        board.node_workspace(node)
    board.save()
    restored = ds.DeepSleep(lambda: repos[0], lambda: '')
    assert restored.nodes['node'].state == 'failed'
    assert restored.nodes['node'].workspace == str(repos[1])
    repos[1].unlink()
    repos[1].mkdir()
    with pytest.raises(ValueError, match='replaced'):
        board.node_workspace(node)


async def test_cross_repo_routes_refused_but_owner_explicit_channel_still_works(repos, inline):
    calls = []
    def request(base, token, payload):
        calls.append(payload)
        return dict(payload, state='completed', result='ok', error='')
    board = ds.DeepSleep(lambda: repos[0], lambda: '', child_request=request)
    a, b = ready(board, 'a', repos[0]), ready(board, 'b', repos[1])
    for auto in (True, False):
        with pytest.raises(ValueError, match='one repository'):
            board._link('a', 'b', auto)
    with pytest.raises(ValueError, match='one repository'):
        await board.send('b', 'unexpected sharing', source='a')
    assert not calls
    data = {'id': 'owner-message', 'targets': ['a', 'b'], 'prompt': 'Owner explicitly asks both'}
    await board.channel_send(data)
    await board.channel_send(data)
    assert len(calls) == 2
    assert 'private-' not in json.dumps(board.snapshot())
    assert identity(a) != identity(SimpleNamespace(bridge_token=a.bridge_token, launch_generation=a.launch_generation, workspace=b.workspace))


async def test_child_identity_rejects_workspace_drift_session_drift_and_stale_generation(repos, inline):
    board = ds.DeepSleep(lambda: repos[0], lambda: '')
    n = ready(board, 'n', repos[1])
    n.session_id = 'child-one'
    for bad in ({'workspace': str(repos[0]), 'session_id': 'child-one'},
                {'workspace': str(repos[1]), 'session_id': 'other-child'}):
        board._session_request = lambda *args: bad
        n.state, n.address = 'ready', ('http://127.0.0.1:9', 'private')
        with pytest.raises(ValueError, match='does not match'):
            await board.verify_child(n)
        assert n.state == 'failed' and n.address is None
    def changed(*args):
        n.launch_generation += 1
        return {'workspace': str(repos[1]), 'session_id': 'child-one'}
    n.address = ('http://127.0.0.1:9', 'private')
    board._session_request = changed
    with pytest.raises(ValueError, match='changed while'):
        await board.verify_child(n)


def test_model_message_board_uses_callers_repository(repos, monkeypatch):
    seen = []
    class Ram:
        def post(self, session, text, **kwargs):
            return SimpleNamespace(id=1, thread=1)
    monkeypatch.setattr(ds.Board, 'for_workspace', lambda path: seen.append(path) or Ram())
    board = ds.DeepSleep(lambda: repos[0], lambda: '')
    for index, path in enumerate(repos):
        node = ready(board, f'n{index}', path)
        board._board_op(node, 'board_post', {'text': 'own project only'})
    assert seen == repos


async def test_automatic_workflow_cannot_span_repository_bindings(repos):
    board = ds.DeepSleep(lambda: repos[0], lambda: '')
    ready(board, 'a', repos[0])
    ready(board, 'b', repos[1])
    f = board.factory
    await f.action({'action': 'factory_flow_link', 'source': 'a', 'target': 'b', 'source_port': 'out', 'revision': f.revision})
    with pytest.raises(ValueError, match='one repository'):
        await f.action({'action': 'factory_workflow_start', 'run_id': 'no-cross', 'start': 'a', 'input': 'test', 'revision': f.revision})
    assert not f.workflow_runs
    await f.shutdown()


@pytest.mark.parametrize('case', ['valid', 'wrong_repo', 'unsafe_file', 'unrelated_pid'])
async def test_discovery_requires_private_owned_child_and_matching_session(repos, tmp_path, monkeypatch, case):
    board = ds.DeepSleep(lambda: repos[0], lambda: '')
    node = ready(board, 'child', repos[1])
    node.state, node.address, node.process = 'starting', None, SimpleNamespace(pid=123, returncode=None)
    discovery = tmp_path / 'session.json'
    discovery.write_text(json.dumps({'pid': 456, 'url': 'http://127.0.0.1:9/#token=secret'}))
    discovery.chmod(0o644 if case == 'unsafe_file' else 0o600)
    monkeypatch.setattr(ds, '_descendant', lambda pid, parent: case != 'unrelated_pid')
    calls = []
    def session(*args):
        calls.append('session')
        return {'workspace': str(repos[0] if case == 'wrong_repo' else repos[1]), 'session_id': 'managed-one'}
    board._session_request = session
    board._request = lambda *args, **kwargs: []
    async def inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)
    async def finish(*args):
        raise asyncio.CancelledError
    monkeypatch.setattr(asyncio, 'to_thread', inline)
    monkeypatch.setattr(asyncio, 'sleep', finish)
    with pytest.raises(asyncio.CancelledError):
        await board._watch(node, discovery)
    assert bool(node.address) == (case == 'valid')
    if case == 'valid':
        assert node.session_id == 'managed-one' and node.state == 'ready'
    if case in ('unsafe_file', 'unrelated_pid'):
        assert not calls


async def test_files_response_is_discarded_if_node_restarts_during_read(repos, monkeypatch):
    server = StudioServer(EventBus(), session={'workspace': str(repos[0])})
    node = ready(server._board(), 'node', repos[1])
    async def changed(fn, *args):
        result = fn(*args)
        node.launch_generation += 1
        return result
    monkeypatch.setattr('dream.gui.server.run_in_threadpool', changed)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1') as client:
        result = await client.post('/api/deepsleep/files', headers={'x-dream-token': server.token}, json={'node': 'node'})
    assert result.status_code == 409 and 'only-1.txt' not in result.text


async def test_native_registration_cleanup_keeps_other_repository_running(repos, monkeypatch):
    board = ds.DeepSleep(lambda: repos[0], lambda: '')
    a, b = ready(board, 'a', repos[0], 'grok'), ready(board, 'b', repos[1], 'grok')
    for node in (a, b):
        node.profile, node.process = 'native', SimpleNamespace(returncode=None)
    calls = []
    async def run(command, **kwargs):
        calls.append((command, kwargs['cwd']))
        return SimpleNamespace(returncode=0, timed_out=False, output=b'')
    monkeypatch.setattr(ds, 'run_owned', run)
    await board._save_board_entry(a, '/fixture/cli', {}, repos[0])
    await board._save_board_entry(b, '/fixture/cli', {}, repos[1])
    assert [cwd for _, cwd in calls] == repos[:2]
    a.process.returncode = 0
    await board._drop_board_entry(a)
    assert len(calls) == 2
    del board.nodes[a.id]
    b.process.returncode = 0
    await board._drop_board_entry(b)
    assert len(calls) == 2  # Retain entries: CLI APIs cannot prove compare-and-remove ownership.
    assert not board._board_entries


async def test_manual_predecessor_results_cannot_cross_repositories(repos):
    board = ds.DeepSleep(lambda: repos[0], lambda: '')
    ready(board, 'a', repos[0])
    b = ready(board, 'b', repos[1])
    f = board.factory
    for key in ('prior', 'next'):
        await f.action({'action': 'factory_create', 'id': key, 'kind': 'task', 'title': key, 'prompt': 'Work'})
    await f.action({'action': 'factory_link', 'source': 'prior', 'target': 'next', 'revision': f.revision})
    f.runs['prior-run'] = dict(id='prior-run', node='prior', target='a', revision=f.revision,
                               state='completed', result='Private repo A output', error='', workspace=str(repos[0]))
    f.nodes['prior']['last_run'] = 'prior-run'
    with pytest.raises(ValueError, match='different repository'):
        f._context(f.nodes['next'], b)
    f._save()
    board.save()
    restored = ds.DeepSleep(lambda: repos[0], lambda: '')
    assert restored.factory.runs['prior-run']['workspace'] == str(repos[0])
    await f.shutdown()


@pytest.mark.parametrize('workspace', ['', 'relative/repo', None, 42, '/tmp/\0bad'])
def test_invalid_workspace_is_not_replaced_by_main_project(repos, workspace):
    board = ds.DeepSleep(lambda: repos[0], lambda: '')
    with pytest.raises(ValueError):
        board._node_config({'provider': 'codex', 'workspace': workspace})
    assert not board.nodes


async def test_stale_delivery_cannot_settle_replacement_launch(repos, inline):
    board = ds.DeepSleep(lambda: repos[0], lambda: '')
    node = ready(board, 'a', repos[0])
    def response(base, token, envelope):
        node.launch_generation += 1
        return dict(envelope, state='completed', result='stale result', error='')
    board._request = response
    result = await board.send('a', 'task', message_id='one')
    assert result['state'] == 'interrupted' and not result['result']
    repeated = await board.send('a', 'task', message_id='one')
    assert repeated == result and node.launch_generation == 1
