"""Checkpoint authorization and concurrent writer regressions; temporary state only."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from lease_isolation import isolated_lease_dir  # noqa: F401

from dream.core.checkpoints import CheckpointStore
from dream.tools import checkpoint_tools
from dream.tools.context import bind_context


def test_restore_rejects_traversal_record_before_deleting(tmp_path):
    store = CheckpointStore(tmp_path / 'store')
    victim = tmp_path / 'victim'
    victim.write_text('keep')
    (tmp_path / 'foreign.json').write_text(json.dumps({
        'id': '0001', 'entries': [{'path': str(victim), 'before': None}],
    }))
    with pytest.raises(KeyError):
        store.restore('../foreign', force=True)
    assert victim.read_text() == 'keep'


def test_tools_cannot_list_or_restore_another_workspace(tmp_path, monkeypatch):
    from dream import config
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'var')
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir(); b.mkdir()
    file = a / 'secret.txt'
    file.write_text('original')
    store = CheckpointStore(config.VAR_DIR / 'checkpoints')
    cid = store.take('private project prompt', [file])
    file.write_text('new')
    store.seal(cid)
    # Simulates the actual model-facing boundary with two explicitly bound Engines.
    with bind_context(SimpleNamespace(workspace=b, session_id='b-session')):
        listed = asyncio.run(checkpoint_tools.checkpoint_list.handler({}))
        restored = asyncio.run(checkpoint_tools.checkpoint_restore.handler({'checkpoint_id': cid, 'force': True}))
    assert 'private project prompt' not in str(listed)
    assert restored.get('is_error')
    assert file.read_text() == 'new'
    with bind_context(SimpleNamespace(workspace=a, session_id='restarted-a-session')):
        restored = asyncio.run(checkpoint_tools.checkpoint_restore.handler({'checkpoint_id': cid}))
    assert not restored.get('is_error')
    assert file.read_text() == 'original'


def test_concurrent_writers_keep_every_checkpoint(tmp_path):
    # Hold the first writer after allocating its ID. The second writer must wait
    # on the store lock rather than allocate the same ID and overwrite it.
    import threading
    root = tmp_path / 'store'
    first, second = CheckpointStore(root), CheckpointStore(root)
    entered, release, second_started = threading.Event(), threading.Event(), threading.Event()
    original = first._observe
    def observe(path):
        entered.set()
        assert release.wait(5)
        return original(path)
    first._observe = observe
    def take_second():
        second_started.set()
        return second.take('second', [tmp_path / 'b'])
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(first.take, 'first', [tmp_path / 'a'])
        assert entered.wait(5)
        f2 = pool.submit(take_second)
        assert second_started.wait(5)
        # Release after the competing writer has had an opportunity to allocate.
        import time
        time.sleep(.05)
        release.set()
        ids = [f1.result(), f2.result()]
    assert len(set(ids)) == 2
    assert {row['label'] for row in first.list()} == {'first', 'second'}


@pytest.mark.parametrize('cid', ['../foreign', '/tmp/foreign', '1/../../foreign', '\\foreign', '²', '', '1' * 33])
def test_only_bounded_ascii_numeric_ids_are_accepted(tmp_path, cid):
    store = CheckpointStore(tmp_path / 'store')
    for method in (store.seal, store.diff, store.restore):
        with pytest.raises(KeyError):
            method(cid)


def test_scope_rejects_mixed_legacy_records_and_explicit_foreign_owner(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir(); b.mkdir()
    root = tmp_path / 'store'
    legacy = CheckpointStore(root)
    mixed = legacy.take('mixed private label', [a / 'one', b / 'two'])
    foreign = CheckpointStore(root, workspace=b).take('foreign empty label', [])
    scoped = CheckpointStore(root, workspace=a)
    assert scoped.list() == []
    for cid in (mixed, foreign):
        with pytest.raises(KeyError):
            scoped.diff(cid)
        with pytest.raises(KeyError):
            scoped.restore(cid, force=True)


def test_scope_cannot_be_bypassed_by_changing_a_parent_to_a_symlink(tmp_path):
    ws, outside = tmp_path / 'workspace', tmp_path / 'outside'
    ws.mkdir(); outside.mkdir()
    sub = ws / 'sub'
    sub.mkdir()
    f = sub / 'target'
    f.write_text('old')
    store = CheckpointStore(tmp_path / 'store', workspace=ws)
    cid = store.take('turn', [f])
    f.write_text('new')
    store.seal(cid)
    sub.rename(ws / 'original-sub')
    sub.symlink_to(outside, target_is_directory=True)
    victim = outside / 'target'
    victim.write_text('new')
    assert store.list() == []
    with pytest.raises(KeyError):
        store.restore(cid, force=True)
    assert victim.read_text() == 'new'


def test_checkpoint_metadata_symlinks_are_not_followed(tmp_path):
    store = CheckpointStore(tmp_path / 'store')
    foreign = tmp_path / 'foreign.json'
    foreign.write_text(json.dumps({'id': '0001', 'entries': []}))
    (store.root / '0001.json').symlink_to(foreign)
    assert store.list() == []
    with pytest.raises(KeyError):
        store.restore('1', force=True)


def test_scoped_prune_keeps_other_workspaces_and_their_blobs(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir(); b.mkdir()
    fa, fb = a / 'file', b / 'file'
    fa.write_text('a'); fb.write_text('b')
    sa = CheckpointStore(tmp_path / 'store', workspace=a, limit=1)
    sb = CheckpointStore(tmp_path / 'store', workspace=b, limit=1)
    bid = sb.take('b checkpoint', [fb])
    fb.write_text('new b'); sb.seal(bid)
    sa.take('a first', [fa]); sa.take('a second', [fa])
    assert len(sa.list()) == len(sb.list()) == 1
    assert sb.restore(bid).restored == [str(fb)]
    assert fb.read_text() == 'b'


def test_tools_require_owned_context_and_boolean_force(tmp_path, monkeypatch):
    from dream import config
    from dream.tools import context
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'var')
    # A global fallback from a different Engine must not grant checkpoint access.
    monkeypatch.setattr(context, '_CTX', SimpleNamespace(workspace=tmp_path, session_id='other'))
    result = asyncio.run(checkpoint_tools.checkpoint_list.handler({}))
    assert result.get('is_error') and 'owning session' in str(result)
    assert not (tmp_path / 'var').exists()
    with bind_context(SimpleNamespace(workspace=tmp_path, session_id='owned')):
        result = asyncio.run(checkpoint_tools.checkpoint_restore.handler({'checkpoint_id': '1', 'force': 'false'}))
    assert result.get('is_error') and 'boolean' in str(result)


def test_gui_uses_workspace_scope_and_rejects_invalid_force(tmp_path):
    from dream.gui.server import StudioServer
    from dream.gui.bus import EventBus
    from starlette.testclient import TestClient
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir(); b.mkdir()
    f = a / 'file'; f.write_text('original')
    owner = CheckpointStore(tmp_path / 'store', workspace=a)
    cid = owner.take('private label', [f])
    f.write_text('new'); owner.seal(cid)
    active = [CheckpointStore(tmp_path / 'store', workspace=b)]
    server = StudioServer(EventBus(), checkpoints=lambda: active[0])
    with TestClient(server.app, base_url='http://127.0.0.1') as client:
        headers = {'X-Dream-Token': server.token}
        endpoint = f'/api/checkpoints/{cid}/restore'
        assert client.post(endpoint, json={}).status_code == 401
        assert client.get('/api/checkpoints', headers=headers).json()['checkpoints'] == []
        assert client.get(f'/api/checkpoints/{cid}/diff', headers=headers).status_code == 404
        assert client.post(endpoint, json={'force': True}, headers=headers).status_code == 404
        assert f.read_text() == 'new'
        active[0] = owner
        for body in ({'force': 'false'}, {'force': 1}, [], None):
            response = client.post(endpoint, content=json.dumps(body), headers=headers)
            assert response.status_code == 400
            assert f.read_text() == 'new'
        assert client.post(endpoint, content='{', headers=headers).status_code == 400
        response = client.post(endpoint, json={}, headers=headers)
        assert response.status_code == 200 and response.json()['restored'] == [str(f)]
        assert f.read_text() == 'original'
        retry = client.post(endpoint, json={}, headers=headers).json()
        assert retry['unchanged'] == [str(f)] and retry['restored'] == []


from test_project_library_lifecycle import app as project_app  # noqa: E402, F401


@pytest.mark.parametrize('fail', [False, True])
async def test_project_switch_rebinds_checkpoints_and_rolls_back_on_failure(project_app, tmp_path, monkeypatch, fail):
    from dream.projects.library import ProjectLibrary
    target = tmp_path / 'second'
    target.mkdir()
    project = ProjectLibrary().create('Second', str(target))
    old = project_app.checkpoints
    old.take('old prompt', [tmp_path / 'file'])
    boot = project_app._boot_engine
    def checked_boot():
        assert project_app.checkpoints.workspace == target
        assert project_app.checkpoints.list() == []
        candidate = boot()
        if fail:
            async def fail_start():
                raise RuntimeError('checkpoint fixture startup failure')
            candidate.start = fail_start
        return candidate
    monkeypatch.setattr(project_app, '_boot_engine', checked_boot)
    waiter = asyncio.create_task(project_app._runtime_control({'action': 'project_open', 'project_id': project['id']}))
    request = await asyncio.wait_for(project_app._gui_prompts.get(), 1)
    project_app.owner = asyncio.current_task()
    await project_app._execute_council_control(request)
    if fail:
        with pytest.raises(ValueError, match='fixture startup failure'):
            await waiter
        assert project_app.checkpoints is old
        assert project_app.checkpoints.list()[0]['label'] == 'old prompt'
    else:
        await waiter
        assert project_app.checkpoints.workspace == target
        assert project_app.checkpoints.list() == []


def test_malformed_metadata_is_rejected_before_any_partial_restore(tmp_path):
    store = CheckpointStore(tmp_path / 'store')
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.write_text('original'); b.write_text('original')
    cid = store.take('turn', [a, b])
    a.write_text('new'); b.write_text('new')
    store.seal(cid)
    record = store.root / f'{cid}.json'
    data = json.loads(record.read_text())
    data['entries'][1]['before'] = '../../outside'
    record.write_text(json.dumps(data))
    with pytest.raises(KeyError):
        store.restore(cid, force=True)
    assert a.read_text() == b.read_text() == 'new'


@pytest.mark.parametrize('force', [False, True])
def test_missing_before_cannot_delete_a_file_or_partially_restore(tmp_path, force):
    store = CheckpointStore(tmp_path / 'store')
    first, victim = tmp_path / 'first', tmp_path / 'victim'
    first.write_text('original first')
    victim.write_text('original victim')
    cid = store.take('legacy record', [first, victim])
    first.write_text('new first')
    victim.write_text('new victim')
    store.seal(cid)
    record = store.root / f'{cid}.json'
    data = json.loads(record.read_text())
    del data['entries'][1]['before']
    record.write_text(json.dumps(data))
    with pytest.raises(KeyError):
        store.restore(cid, force=force)
    assert first.read_text() == 'new first'
    assert victim.read_text() == 'new victim'


def test_legacy_explicit_null_before_still_undoes_file_creation(tmp_path):
    legacy = CheckpointStore(tmp_path / 'store')
    created = tmp_path / 'created'
    cid = legacy.take('created file', [created])
    created.write_text('created by turn')
    legacy.seal(cid)
    record = json.loads((legacy.root / f'{cid}.json').read_text())
    assert 'workspace' not in record and record['entries'][0]['before'] is None
    scoped = CheckpointStore(legacy.root, workspace=tmp_path)
    assert scoped.restore(cid).deleted == [str(created)]
    assert not created.exists()


def test_restore_does_not_follow_predictable_temp_symlink(tmp_path):
    f, outside = tmp_path / 'file', tmp_path / 'outside'
    f.write_text('original'); outside.write_text('untouched')
    store = CheckpointStore(tmp_path / 'store')
    cid = store.take('turn', [f])
    f.write_text('new'); store.seal(cid)
    (tmp_path / '.file.dream-restore').symlink_to(outside)
    assert store.restore(cid).restored == [str(f)]
    assert outside.read_text() == 'untouched'


def test_corrupt_or_symlinked_blob_is_never_restored(tmp_path):
    f, outside = tmp_path / 'file', tmp_path / 'outside'
    f.write_text('original'); outside.write_text('private')
    store = CheckpointStore(tmp_path / 'store')
    cid = store.take('turn', [f])
    f.write_text('new'); store.seal(cid)
    sha = store._load(cid)['entries'][0]['before']
    blob = store._blob(sha)
    blob.write_text('corrupted')
    assert store.restore(cid).skipped and f.read_text() == 'new'
    blob.unlink(); blob.symlink_to(outside)
    assert store.restore(cid).skipped and f.read_text() == 'new'
    assert 'private' not in store.diff(cid)


def test_independent_process_writers_and_pruning_preserve_live_blobs(tmp_path):
    import subprocess
    import sys
    from pathlib import Path
    script = tmp_path / 'writer.py'
    script.write_text('''
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from dream.core.checkpoints import CheckpointStore
root, name = Path(sys.argv[2]), sys.argv[3]
file = root.parent / (name + '.txt')
file.write_text(name)
store = CheckpointStore(root, session=name, limit=12)
for index in range(12):
    cid = store.take(name + str(index), [file])
    store.seal(cid)
''')
    repo = Path(__file__).resolve().parents[1]
    processes = [subprocess.Popen([sys.executable, '-B', str(script), str(repo), str(tmp_path / 'store'), name],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                 for name in ['a', 'b', 'c']]
    try:
        for process in processes:
            stdout, stderr = process.communicate(timeout=15)
            assert process.returncode == 0, stdout + stderr
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()  # only this test's temporary fixture writers
                process.wait()
    store = CheckpointStore(tmp_path / 'store')
    rows = store.list()
    assert len(rows) == 12 and rows[0]['id'] == '0036'
    for row in rows:
        record = store._load(row['id'])
        assert all('skip' not in entry and store._blob_bytes(entry['before']) is not None
                   for entry in record['entries'])


@pytest.mark.parametrize('operation', ['write', 'delete', 'diff'])
def test_parent_swap_cannot_redirect_checkpoint_io(tmp_path, monkeypatch, operation):
    ws, outside = tmp_path / 'workspace', tmp_path / 'outside'
    ws.mkdir(); outside.mkdir()
    parent = ws / 'sub'; parent.mkdir()
    file, victim = parent / 'file', outside / 'file'
    store = CheckpointStore(tmp_path / 'store', workspace=ws)
    if operation != 'delete':
        file.write_text('original')
    cid = store.take('turn', [file])
    file.write_text('new')
    victim.write_text('new' if operation != 'diff' else 'private outside content')
    store.seal(cid)
    swapped = False
    def swap():
        nonlocal swapped
        if not swapped:
            parent.rename(ws / 'saved-sub')
            parent.symlink_to(outside, target_is_directory=True)
            swapped = True
    # Write/diff retrieve the old bytes after validation, immediately before
    # touching the current path. Delete compares current bytes before unlinking.
    method = '_blob_bytes' if operation != 'delete' else (
        '_current_at' if hasattr(store, '_current_at') else '_current')
    original = getattr(store, method)
    def race(*args, **kwargs):
        result = original(*args, **kwargs)
        swap()
        return result
    monkeypatch.setattr(store, method, race)
    if operation == 'diff':
        try:
            result = store.diff(cid)
        except OSError:
            result = ''  # A refused path is an acceptable safe outcome.
        assert 'private outside content' not in result
    else:
        store.restore(cid, force=True)
    assert swapped
    assert victim.read_text() == ('private outside content' if operation == 'diff' else 'new')


def test_restore_recreates_missing_subdirectories_but_not_missing_workspace(tmp_path):
    ws = tmp_path / 'workspace'; ws.mkdir()
    parent = ws / 'sub'; parent.mkdir()
    file = parent / 'file'; file.write_text('original')
    store = CheckpointStore(tmp_path / 'store', workspace=ws)
    cid = store.take('delete file', [file])
    file.unlink(); parent.rmdir()
    store.seal(cid)
    assert store.restore(cid).restored == [str(file)]
    assert file.read_text() == 'original'
    file.unlink(); parent.rmdir(); ws.rmdir()
    report = store.restore(cid, force=True)
    assert report.skipped and not report.restored
    assert not ws.exists()


def test_snapshot_blob_write_failure_is_not_recorded_as_file_creation(tmp_path, monkeypatch):
    file = tmp_path / 'file'; file.write_text('original')
    store = CheckpointStore(tmp_path / 'store', workspace=tmp_path)
    def fail(data):
        raise FileNotFoundError('fixture blob directory vanished')
    monkeypatch.setattr(store, '_store_bytes', fail)
    cid = store.take('turn', [file])
    file.write_text('new')
    store.seal(cid)
    report = store.restore(cid, force=True)
    assert report.skipped and not report.deleted
    assert file.read_text() == 'new'


def test_restore_parent_swap_after_load_is_refused(tmp_path, monkeypatch):
    ws, outside = tmp_path / 'workspace', tmp_path / 'outside'
    ws.mkdir(); outside.mkdir()
    parent = ws / 'sub'; parent.mkdir()
    file, victim = parent / 'file', outside / 'file'
    file.write_text('original'); victim.write_text('private')
    store = CheckpointStore(tmp_path / 'store', workspace=ws)
    cid = store.take('turn', [file]); file.write_text('new'); store.seal(cid)
    load = store._load
    def race(*args, **kwargs):
        result = load(*args, **kwargs)
        parent.rename(ws / 'saved-sub')
        parent.symlink_to(outside, target_is_directory=True)
        return result
    monkeypatch.setattr(store, '_load', race)
    report = store.restore(cid, force=True)
    assert report.skipped and not report.restored
    assert victim.read_text() == 'private'


@pytest.mark.parametrize('owner', ['explicit-foreign', 'legacy', 'local-with-foreign-path'])
@pytest.mark.parametrize('failure', [PermissionError, RuntimeError])
def test_foreign_checkpoint_resolution_cannot_disclose_or_break_local_listing(tmp_path, monkeypatch, owner, failure):
    from dream.core import checkpoints
    local, foreign = tmp_path / 'local', tmp_path / 'private-foreign'
    local.mkdir(); foreign.mkdir()
    root = tmp_path / 'store'
    local_file, foreign_file = local / 'file', foreign / 'private-file'
    local_file.write_text('local original'); foreign_file.write_text('private content')
    local_store = CheckpointStore(root, workspace=local)
    local_id = local_store.take('local label', [local_file])
    foreign_store = CheckpointStore(root, workspace=foreign)
    foreign_id = foreign_store.take('private foreign label', [foreign_file])
    record_path = root / f'{foreign_id}.json'
    record = json.loads(record_path.read_text())
    if owner == 'legacy':
        del record['workspace']
    elif owner == 'local-with-foreign-path':
        record['workspace'] = str(local)
    record_path.write_text(json.dumps(record))
    original = checkpoints._abs
    resolved_foreign = []
    def failing_resolve(raw):
        if str(raw).startswith(str(foreign)):
            resolved_foreign.append(str(raw))
            raise failure(f'private resolution error: {foreign_file}')
        return original(raw)
    monkeypatch.setattr(checkpoints, '_abs', failing_resolve)
    rows = local_store.list()
    assert [row['id'] for row in rows] == [local_id]
    for action in (local_store.diff, local_store.restore):
        with pytest.raises(KeyError) as error:
            action(foreign_id)
        assert str(foreign) not in str(error.value)
        assert 'private' not in str(error.value)
    assert resolved_foreign == []
    assert 'private' not in str(rows)
    assert foreign_file.read_text() == 'private content'
    assert local_store.prune(0) == 1
    assert record_path.exists()
    assert local_store._blob_bytes(record['entries'][0]['before']) == b'private content'
    assert resolved_foreign == []  # GC reads references, not foreign files.


def test_owned_path_resolution_errors_have_generic_public_messages(tmp_path, monkeypatch):
    from dream.core import checkpoints
    store = CheckpointStore(tmp_path / 'store', workspace=tmp_path)
    cid = store.take('local turn', [tmp_path / 'local-file'])
    def fail(raw):
        raise PermissionError('private symlink destination from another workspace')
    monkeypatch.setattr(checkpoints, '_abs', fail)
    with pytest.raises(KeyError) as error:
        store.diff(cid)
    assert str(error.value) == "'checkpoint unavailable in this workspace or invalid'"
    assert 'private' not in str(error.value)


def test_mixed_legacy_paths_are_all_checked_lexically_before_resolution(tmp_path, monkeypatch):
    from dream.core import checkpoints
    local, foreign = tmp_path / 'local', tmp_path / 'foreign'
    local.mkdir(); foreign.mkdir()
    store = CheckpointStore(tmp_path / 'store')
    cid = store.take('mixed private label', [local / 'first', foreign / 'second'])
    scoped = CheckpointStore(store.root, workspace=local)
    def unexpected_resolution(raw):
        raise AssertionError('mixed legacy ownership must be rejected before any resolution')
    monkeypatch.setattr(checkpoints, '_abs', unexpected_resolution)
    assert scoped.list() == []
    with pytest.raises(KeyError):
        scoped.restore(cid, force=True)
