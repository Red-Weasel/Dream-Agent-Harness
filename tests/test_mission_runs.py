import asyncio
import json

import pytest

from dream import config
from dream.mission_runs import MissionRunService
from dream.missions import MissionConflict, MissionError, MissionService


class Worker:
    pid = None

    def __init__(self):
        self.queue = asyncio.Queue()
        self.commands = []

    async def events(self):
        while True:
            frame = await self.queue.get()
            if frame is None:
                return
            yield frame

    async def send(self, action, data, run_id):
        self.commands.append((action, data, run_id))

    async def close(self):
        self.queue.put_nowait(None)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    from dream.core import profiles
    monkeypatch.setattr(profiles, 'read_settings', lambda: {})
    monkeypatch.setattr(config, 'DB_PATH', tmp_path / 'memory.sqlite')
    workspace = tmp_path / 'source'
    workspace.mkdir()
    (workspace / 'result.txt').write_text('current dirty bytes')
    missions = MissionService(workspace)
    mission = missions.mutate('create', {'title': 'Build', 'goal': 'Build reviewed output'})
    mission = missions.mutate('task_add', {'mission_id': mission['id'], 'expected_revision': mission['revision'], 'title': 'Output'})
    payload = {'mission_id': mission['id'], 'expected_revision': mission['revision'],
               'options': {'provider': 'codex', 'model': 'test-model'},
               'tasks': [{'task_id': mission['tasks'][0]['id'], 'allowed_paths': ['result.txt'],
                          'acceptance': [{'path': 'result.txt', 'text': 'accepted'}]}]}
    return workspace, payload


def test_launch_isolated_idempotent_and_one_active(tmp_path, setup):
    async def scenario():
        workspace, payload = setup
        launches = []
        def factory(path):
            launches.append(json.loads(path.read_text()))
            return Worker()
        svc = MissionRunService(tmp_path / 'runs', factory)
        kw = {'workspace': workspace, 'session_id': 'chat-one'}
        preview = await svc.dispatch('run_preview', payload, **kw)
        start = {**payload, 'request_id': 'launch', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}
        result = await svc.dispatch('run_start', start, **kw)
        retry = await svc.dispatch('run_start', start, **kw)
        assert result['run_id'] == retry['run_id']
        assert len(launches) == 1
        manifest = launches[0]
        assert manifest['execution_workspace'] != str(workspace)
        from pathlib import Path
        assert (Path(manifest['execution_workspace']) / 'result.txt').read_text() == 'current dirty bytes'
        with pytest.raises(MissionConflict):
            await svc.dispatch('run_start', {**start, 'request_id': 'second'}, **kw)
        assert len((await svc.dispatch('run_list', {}, **kw))['runs']) == 1
        await svc.close()
    asyncio.run(scenario())


def test_preview_is_read_only_and_stale_source_blocks_launch(tmp_path, setup):
    async def scenario():
        workspace, payload = setup
        def forbidden(_):
            raise AssertionError('must not launch')
        svc = MissionRunService(tmp_path / 'runs', forbidden)
        kw = {'workspace': workspace, 'session_id': 'chat'}
        preview = await svc.dispatch('run_preview', payload, **kw)
        (workspace / 'result.txt').write_text('new bytes')
        with pytest.raises(MissionConflict):
            await svc.dispatch('run_start', {**payload, 'request_id': 'start', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}, **kw)
        assert (await svc.dispatch('run_list', {}, **kw))['runs'][0]['status'] == 'launch_failed'
        await svc.close()
    asyncio.run(scenario())


def test_scope_guard_invalid_plan_and_forged_result_fail_closed(tmp_path, setup):
    async def scenario():
        workspace, payload = setup
        worker = Worker()
        svc = MissionRunService(tmp_path / 'runs', lambda _: worker)
        kw = {'workspace': workspace, 'session_id': 'chat'}
        with pytest.raises(MissionError):
            await svc.dispatch('run_preview', {**payload, 'options': {'provider': 'local', 'model': 'x'}}, **kw)
        def switched():
            raise MissionConflict('switched')
        with pytest.raises(MissionConflict):
            await svc.dispatch('run_preview', payload, guard=switched, **kw)
        preview = await svc.dispatch('run_preview', payload, **kw)
        run = await svc.dispatch('run_start', {**payload, 'request_id': 'start', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}, **kw)
        rid = run['run_id']
        await worker.queue.put({'kind': 'result', 'run_id': rid, 'seq': 1,
                                'data': {'status': 'done', 'accepted': True, 'schedule_id': 'fake', 'completion_evidence': {'forged': True}}})
        await asyncio.wait_for(svc.readers[rid], 2)
        status = await svc.dispatch('run_status', {'run_id': rid}, **kw)
        assert status['status'] == 'needs_attention'
        with pytest.raises(MissionConflict):
            await svc.dispatch('run_integrate', {**payload, 'request_id': 'integrate', 'run_id': rid, 'review_sha256': 'fake'}, **kw)
        other = tmp_path / 'other'
        other.mkdir()
        with pytest.raises(MissionError):
            await svc.dispatch('run_status', {'run_id': rid}, workspace=other, session_id='other')
        await svc.close()
    asyncio.run(scenario())


def test_restart_never_replays_a_run(tmp_path, setup):
    async def scenario():
        workspace, payload = setup
        svc = MissionRunService(tmp_path / 'runs', lambda _: Worker())
        kw = {'workspace': workspace, 'session_id': 'chat'}
        preview = await svc.dispatch('run_preview', payload, **kw)
        run = await svc.dispatch('run_start', {**payload, 'request_id': 'start', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}, **kw)
        reopened = MissionRunService(tmp_path / 'runs', lambda _: pytest.fail('replayed'))
        status = await reopened.dispatch('run_status', {'run_id': run['run_id']}, **kw)
        assert status['status'] == 'starting'
        assert status['run']['capabilities']['resume'] is False
        await reopened.close()
        await svc.close()
    asyncio.run(scenario())


def test_live_pause_permission_and_explicit_interrupted_recovery(tmp_path, setup):
    async def scenario():
        workspace, payload = setup
        workers, manifests = [], []
        def factory(path):
            manifests.append(json.loads(path.read_text()))
            worker = Worker()
            workers.append(worker)
            return worker
        svc = MissionRunService(tmp_path / 'runs', factory)
        kw = {'workspace': workspace, 'session_id': 'chat'}
        preview = await svc.dispatch('run_preview', payload, **kw)
        result = await svc.dispatch('run_start', {**payload, 'request_id': 'launch', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}, **kw)
        run = result['run']
        rid = run['run_id']
        worker = workers[0]
        async def event(kind, seq, data):
            await worker.queue.put({'kind': kind, 'run_id': rid, 'seq': seq, 'data': data})
            await asyncio.sleep(0)
        await event('ready', 1, {'workspace': run['execution_workspace'], 'project': run['execution_project']})
        mutation = {**payload, 'run_id': rid}
        await svc.dispatch('run_pause', {**mutation, 'request_id': 'pause'}, **kw)
        assert worker.commands[-1][0] == 'pause'
        await event('control_ack', 2, {'action': 'pause', 'request_id': 'pause', 'status': 'paused'})
        assert (await svc.dispatch('run_status', {'run_id': rid}, **kw))['status'] == 'paused'
        await svc.dispatch('run_resume', {**mutation, 'request_id': 'resume'}, **kw)
        await event('control_ack', 3, {'action': 'resume', 'request_id': 'resume', 'status': 'running'})
        await event('permission', 4, {'request_id': 'claim-one:permission-one'})
        with pytest.raises(MissionConflict):
            await svc.dispatch('run_permission', {**mutation, 'request_id': 'deny-bad', 'permission_id': 'missing', 'decision': 'deny'}, **kw)
        await svc.dispatch('run_permission', {**mutation, 'request_id': 'deny', 'permission_id': 'claim-one:permission-one', 'decision': 'deny'}, **kw)
        assert worker.commands[-1][1]['allowed'] is False
        assert worker.commands[-1][1]['request_id'] == 'claim-one:permission-one'
        assert len((await svc.dispatch('run_status', {'run_id': rid}, **kw))['run']['permissions']) == 1
        await event('control_ack', 5, {'action': 'permission', 'request_id': 'claim-one:permission-one', 'status': 'resolved'})
        assert (await svc.dispatch('run_status', {'run_id': rid}, **kw))['run']['permissions'] == []
        await event('result', 6, {'status': 'need_input', 'schedule_id': 'schedule-one', 'accepted': False})
        await worker.queue.put(None)
        await asyncio.sleep(0)
        assert (await svc.dispatch('run_status', {'run_id': rid}, **kw))['status'] == 'needs_attention'
        assert len(workers) == 1
        with pytest.raises(MissionError):
            await svc.dispatch('run_resume', {**mutation, 'request_id': 'missing-review'}, **kw)
        await svc.dispatch('run_resume', {**mutation, 'request_id': 'recover', 'note': 'Reviewed the saved action evidence.', 'reconciled_actions': {}, 'reconciled_checks': {}}, **kw)
        assert len(workers) == 2
        assert manifests[-1]['execution_workspace'] == manifests[0]['execution_workspace']
        assert manifests[-1]['plan'] == manifests[0]['plan']
        assert manifests[-1]['options'] == manifests[0]['options']
        assert manifests[-1]['resume']['schedule_id'] == 'schedule-one'
        from pathlib import Path
        assert 'resume' not in json.loads((Path(manifests[0]['state_dir']) / 'manifest.json').read_text())
        await svc.close()
    asyncio.run(scenario())


def test_registry_refuses_symlinks_and_is_private(tmp_path):
    target = tmp_path / 'outside'
    target.mkdir()
    link = tmp_path / 'link'
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(OSError):
        MissionRunService(link / 'runs')
    assert not (target / 'runs').exists()
    root = tmp_path / 'runs'
    root.mkdir()
    (root / 'registry.sqlite3').symlink_to(target / 'db')
    with pytest.raises(OSError):
        MissionRunService(root)
    (root / 'registry.sqlite3').unlink()
    svc = MissionRunService(root)
    assert root.stat().st_mode & 0o777 == 0o700
    assert (root / 'registry.sqlite3').stat().st_mode & 0o777 == 0o600
    asyncio.run(svc.close())


def test_concurrent_hosts_cannot_launch_twice(tmp_path, setup):
    async def scenario():
        workspace, payload = setup
        admitted, finish = asyncio.Event(), asyncio.Event()
        async def slow_factory(_):
            admitted.set()
            await finish.wait()
            return Worker()
        first = MissionRunService(tmp_path / 'runs', slow_factory)
        second = MissionRunService(tmp_path / 'runs', lambda _: pytest.fail('duplicate'))
        kw = {'workspace': workspace, 'session_id': 'chat'}
        preview = await first.dispatch('run_preview', payload, **kw)
        request = {**payload, 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256'], 'request_id': 'first'}
        launching = asyncio.create_task(first.dispatch('run_start', request, **kw))
        await admitted.wait()
        with pytest.raises(MissionConflict):
            await second.dispatch('run_start', {**request, 'request_id': 'second'}, **kw)
        with pytest.raises(MissionConflict):
            await second.dispatch('run_start', {**request, 'plan_sha256': 'changed'}, **kw)
        finish.set()
        await launching
        await first.close()
        await second.close()
    asyncio.run(scenario())


def test_explicit_abandon_retains_unknown_runtime_and_releases_only_planning(tmp_path, setup):
    async def scenario():
        workspace, payload = setup
        original = MissionRunService(tmp_path / 'runs', lambda _: Worker())
        kw = {'workspace': workspace, 'session_id': 'chat'}
        preview = await original.dispatch('run_preview', payload, **kw)
        result = await original.dispatch('run_start', {**payload, 'request_id': 'first', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}, **kw)
        await original.close()
        reopened = MissionRunService(tmp_path / 'runs', lambda _: Worker())
        base = {'mission_id': payload['mission_id'], 'expected_revision': payload['expected_revision'], 'run_id': result['run_id'], 'request_id': 'leave', 'note': 'Reviewed; retain files and leave this task unfinished.'}
        with pytest.raises(MissionError):
            await reopened.dispatch('run_abandon', base, **kw)
        abandoned = await reopened.dispatch('run_abandon', {**base, 'acknowledge_runtime_uncertainty': True}, **kw)
        assert abandoned['status'] == 'unfinished'
        assert abandoned['run']['runtime_unconfirmed'] is True
        assert 'no process was stopped' in abandoned['run']['reason']
        fresh = await reopened.dispatch('run_start', {**payload, 'request_id': 'second', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}, **kw)
        assert fresh['run_id'] != result['run_id']
        await reopened.close()
    asyncio.run(scenario())


def test_service_manifest_matches_real_worker_contract(tmp_path, setup):
    async def scenario():
        from dream.mission_worker import validate_manifest
        workspace, payload = setup
        observed = []
        def factory(path):
            manifest = json.loads(path.read_text())
            validate_manifest(manifest)
            observed.append(manifest)
            return Worker()
        svc = MissionRunService(tmp_path / 'runs', factory)
        kw = {'workspace': workspace, 'session_id': 'chat'}
        preview = await svc.dispatch('run_preview', payload, **kw)
        await svc.dispatch('run_start', {**payload, 'request_id': 'start', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}, **kw)
        assert observed[0]['plan']['acceptance'] == ''
        assert observed[0]['plan']['decisions'] == ''
        assert observed[0]['options']['mode'] == 'accept-edits'
        await svc.close()
    asyncio.run(scenario())


def test_snapshot_io_keeps_registry_reads_and_event_loop_available(tmp_path, setup, monkeypatch):
    from threading import Event
    from dream import mission_workspaces
    async def scenario():
        workspace, payload = setup
        svc = MissionRunService(tmp_path / 'runs', lambda _: Worker())
        kw = {'workspace': workspace, 'session_id': 'chat'}
        preview = await svc.dispatch('run_preview', payload, **kw)
        entered, release = Event(), Event()
        original = mission_workspaces.snapshot
        def slow(*args, **kwargs):
            entered.set()
            assert release.wait(5), 'test did not release snapshot barrier'
            return original(*args, **kwargs)
        monkeypatch.setattr(mission_workspaces, 'snapshot', slow)
        launching = asyncio.create_task(svc.dispatch('run_start', {**payload, 'request_id': 'start', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}, **kw))
        try:
            async with asyncio.timeout(2):
                while not entered.is_set():
                    await asyncio.sleep(.005)
                listed = await svc.dispatch('run_list', {}, **kw)
                assert listed['runs'][0]['status'] == 'preparing'
                status = await svc.dispatch('run_status', {'run_id': listed['runs'][0]['run_id']}, **kw)
                assert status['status'] == 'preparing'
                assert not launching.done()
        finally:
            release.set()
        await launching
        await svc.close()
    asyncio.run(scenario())


def test_foreign_live_worker_cannot_have_admission_rotated(tmp_path, setup):
    import fcntl
    from pathlib import Path
    async def scenario():
        workspace, payload = setup
        first = MissionRunService(tmp_path / 'runs', lambda _: Worker())
        kw = {'workspace': workspace, 'session_id': 'chat'}
        preview = await first.dispatch('run_preview', payload, **kw)
        run = await first.dispatch('run_start', {**payload, 'request_id': 'start', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}, **kw)
        rid = run['run_id']
        state = tmp_path / 'runs' / rid / 'state'
        admission = (state / 'admission.json').read_bytes()
        lock = (state / '.worker.lock').open('w')
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        second = MissionRunService(tmp_path / 'runs', lambda _: pytest.fail('competing launch'))
        try:
            status = await second.dispatch('run_status', {'run_id': rid}, **kw)
            assert status['status'] == 'starting'
            # A saved interrupted record still cannot rotate a lease held by the original worker.
            with first._transaction() as conn:
                record = first._load(conn, rid, str(workspace))
                record['status'], record['schedule_id'] = 'needs_attention', 'schedule-one'
                first._save(conn, record)
            with pytest.raises(MissionConflict, match='owns'):
                await second.dispatch('run_resume', {'mission_id': payload['mission_id'], 'expected_revision': payload['expected_revision'], 'run_id': rid, 'request_id': 'resume', 'note': 'Reviewed the interruption.'}, **kw)
            assert (state / 'admission.json').read_bytes() == admission
            assert Path(run['run']['execution_workspace']).exists()
        finally:
            lock.close()
            await second.close()
            await first.close()
    asyncio.run(scenario())


def test_real_launcher_ignores_project_python_shadowing(tmp_path, monkeypatch):
    from dream.mission_runs import JsonWorker
    async def scenario():
        untrusted = tmp_path / 'project'
        untrusted.mkdir()
        (untrusted / 'dream').mkdir()
        sentinel = tmp_path / 'executed'
        exploit = f'from pathlib import Path; Path({str(sentinel)!r}).write_text("bad")\n'
        (untrusted / 'dream' / '__init__.py').write_text(exploit)
        (untrusted / 'dream' / 'mission_worker.py').write_text(exploit)
        (untrusted / 'sitecustomize.py').write_text(exploit)
        private = tmp_path / 'private'
        private.mkdir()
        manifest = private / 'manifest.json'
        manifest.write_text('{}')
        monkeypatch.chdir(untrusted)
        monkeypatch.setenv('PYTHONPATH', str(untrusted))
        worker = await JsonWorker.start(manifest)
        await asyncio.wait_for(worker.process.wait(), 5)
        assert worker.process.returncode != 0  # trusted validator rejects the incomplete manifest
        assert not sentinel.exists()
        await worker.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('late_failure', [False, True])
def test_terminal_worker_cannot_overwrite_integration_intent(tmp_path, setup, monkeypatch, late_failure):
    from pathlib import Path
    import threading
    from dream import mission_runs, mission_workspaces

    class LateWorker(Worker):
        async def events(self):
            async for frame in super().events():
                if frame == 'late-error':
                    raise OSError('late transport failure')
                yield frame

    async def scenario():
        workspace, payload = setup
        worker = LateWorker()
        svc = MissionRunService(tmp_path / 'runs', lambda _: worker)
        kw = {'workspace': workspace, 'session_id': 'chat'}
        preview = await svc.dispatch('run_preview', payload, **kw)
        started = await svc.dispatch('run_start', {**payload, 'request_id': 'start', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}, **kw)
        rid = started['run_id']
        execution = Path(started['run']['execution_workspace'])
        (execution / 'result.txt').write_text('accepted changed bytes')
        monkeypatch.setattr(mission_runs, '_verified', lambda *_: True)  # isolate state/transport boundary; actual proof covered by root real-child tests
        worker.queue.put_nowait({'kind': 'result', 'run_id': rid, 'seq': 1, 'data': {'status': 'done', 'accepted': True, 'schedule_id': 'actual-fixture', 'completion_evidence': {'workspace_digest': __import__('dream.mission_execution', fromlist=['workspace_digest']).workspace_digest(execution)}}})
        for _ in range(100):
            observed = await svc.dispatch('run_status', {'run_id': rid}, **kw)
            if observed['status'] == 'accepted':
                break
            await asyncio.sleep(.005)
        assert observed['status'] == 'accepted'
        review = await svc.dispatch('run_review', {'run_id': rid}, **kw)
        entered, released = threading.Event(), threading.Event()
        integrate = mission_workspaces.integrate
        calls = []
        def barrier(*args, **kwargs):
            entered.set()
            assert released.wait(5)
            calls.append(True)
            return integrate(*args, **kwargs)
        monkeypatch.setattr(mission_workspaces, 'integrate', barrier)
        pending = asyncio.create_task(svc.dispatch('run_integrate', {**payload, 'run_id': rid, 'request_id': 'integrate', 'review_sha256': review['review']['review_sha256']}, **kw))
        try:
            for _ in range(100):
                if entered.is_set():
                    break
                await asyncio.sleep(.005)
            assert entered.is_set()
            worker.queue.put_nowait('late-error' if late_failure else None)
            await asyncio.wait_for(svc.readers[rid], 2)
            assert (await svc.dispatch('run_status', {'run_id': rid}, **kw))['status'] == 'integrating'
        finally:
            released.set()
        final = await pending
        assert final['status'] == 'integrated'
        assert (workspace / 'result.txt').read_text() == 'accepted changed bytes'
        assert len(calls) == 1
        await svc.close()
    asyncio.run(scenario())


def test_historical_verified_prerequisite_does_not_authorize_omission(tmp_path, setup):
    workspace, payload = setup
    svc = MissionRunService(tmp_path / 'runs', lambda _: Worker())
    tid = payload['tasks'][0]['task_id']
    mission = {'goal': 'Mission', 'acceptance': 'checked', 'decisions': '', 'tasks': [
        {'id': tid, 'title': 'Dependent', 'depends_on': [999], 'notes': '', 'deliverable': '', 'owner': ''},
        {'id': 999, 'title': 'Old prerequisite', 'depends_on': [], 'column': 'verified', 'managed_receipt': 'historical', 'managed_run': 'old'},
    ]}
    with pytest.raises(MissionError, match='999.*historical'):
        svc._plan(mission, {**payload, 'options': {**payload['options'], 'strategy': 'swarm'}})
    asyncio.run(svc.close())


def test_crashed_swarm_discovers_durable_schedule_without_terminal_frame(tmp_path, setup):
    from pathlib import Path
    from dream.core.run_state import RunState
    from dream.mission_swarm_store import SwarmStore

    async def scenario():
        workspace, payload = setup
        payload = {**payload, 'options': {**payload['options'], 'strategy': 'swarm'}}
        ledgers = []
        worker = Worker()
        def factory(path):
            manifest = json.loads(path.read_text())
            (Path(manifest['state_dir']) / 'worker-owner.json').write_text(json.dumps({'pid': 2147483647, 'proc_start_ticks': '1'}))
            store = SwarmStore(manifest['state_dir'])
            store.create(manifest)
            claim = store.reserve_task(payload['tasks'][0]['task_id'])
            (Path(claim['state_dir']) / 'worker-owner.json').write_text(json.dumps({'pid': 2147483647, 'proc_start_ticks': '1'}))
            (Path(claim['state_dir']) / '.worker.lock').touch()
            base = Path(claim['state_dir']) / 'schedules'
            child = RunState(base / 'children')
            child.record('check_started', phase_check={'id': 'actual-check', 'status': 'started', 'check_name': 'Review output', 'check_version': 'v1'})
            child.close()
            schedule = RunState(base)
            schedule.record('schedule_checkpoint', phase_schedule={'cursor': 0, 'phases': [{'run_id': child.run_id}], 'dispatches': 1, 'deadline': store.snapshot()['deadline']})
            schedule.close()
            ledgers.append((claim, schedule.path / 'ledger.jsonl'))
            worker.queue.put_nowait(None)  # process vanished before ready/checkpoint/result
            return worker
        svc = MissionRunService(tmp_path / 'runs', factory)
        kw = {'workspace': workspace, 'session_id': 'chat'}
        preview = await svc.dispatch('run_preview', payload, **kw)
        start = await svc.dispatch('run_start', {**payload, 'request_id': 'start', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}, **kw)
        rid = start['run_id']
        await asyncio.wait_for(svc.readers[rid], 2)
        status = await svc.dispatch('run_status', {'run_id': rid}, **kw)
        assert status['status'] == 'needs_attention'
        assert status['run']['schedule_id'] == rid
        assert status['run']['capabilities']['resume']
        recovery = status['run']['recovery']
        assert recovery['checks'][0]['id'] == ledgers[0][0]['claim_token'] + ':actual-check'
        assert recovery['checks'][0]['task_id'] == payload['tasks'][0]['task_id']
        ledgers[0][1].rename(ledgers[0][1].with_suffix('.retained'))
        missing = await svc.dispatch('run_status', {'run_id': rid}, **kw)
        assert not missing['run']['capabilities']['resume']
        assert not missing['run']['recovery']['available']
        assert missing['run']['recovery']['reason']
        with pytest.raises(MissionConflict):
            await svc.dispatch('run_resume', {**payload, 'run_id': rid, 'request_id': 'resume', 'note': 'Review'}, **kw)
        await svc.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('strategy', ['sequence', 'swarm'])
def test_owned_worker_status_never_inspects_active_recovery_journals(tmp_path, setup, monkeypatch, strategy):
    from dream.core import run_state
    async def scenario():
        workspace, payload = setup
        payload = {**payload, 'options': {**payload['options'], 'strategy': strategy}}
        worker = Worker()
        svc = MissionRunService(tmp_path / 'runs', lambda _: worker)
        kw = {'workspace': workspace, 'session_id': 'chat'}
        preview = await svc.dispatch('run_preview', payload, **kw)
        start = await svc.dispatch('run_start', {**payload, 'request_id': 'start', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}, **kw)
        worker.queue.put_nowait({'kind': 'checkpoint', 'run_id': start['run_id'], 'seq': 1, 'data': {'schedule_id': 'fixture-live-schedule'}})
        for _ in range(100):
            with svc._transaction() as conn:
                saved = svc._load(conn, start['run_id'], str(workspace))
            if saved.get('schedule_id'):
                break
            await asyncio.sleep(.005)
        assert saved['schedule_id'] == 'fixture-live-schedule'
        monkeypatch.setattr(run_state, 'inspect_run', lambda *_: pytest.fail('Live polling must not inspect any schedule or child journal'))
        observed = await svc.dispatch('run_status', {'run_id': start['run_id']}, **kw)
        assert not observed['run']['recovery']['available']
        assert 'still live' in observed['run']['recovery']['reason']
        await svc.close()
    asyncio.run(scenario())


def test_recovery_poll_and_resume_share_cross_host_admission_fence(tmp_path, setup, monkeypatch):
    import threading
    from dream import mission_runs
    async def scenario():
        workspace, payload = setup
        initial_worker = Worker()
        first = MissionRunService(tmp_path / 'runs', lambda _: initial_worker)
        kw = {'workspace': workspace, 'session_id': 'chat'}
        preview = await first.dispatch('run_preview', payload, **kw)
        start = await first.dispatch('run_start', {**payload, 'request_id': 'start', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}, **kw)
        rid = start['run_id']
        initial_worker.queue.put_nowait(None)
        await first.readers[rid]
        with first._transaction() as conn:
            saved = first._load(conn, rid, str(workspace))
            saved.update(schedule_id='saved-schedule', pid=2147483647, proc_start_ticks='1', host_pid=2147483647, host_start_ticks='1')
            first._save(conn, saved)
        await first.close()
        entered, release = threading.Event(), threading.Event()
        launch_entered, launch_release = asyncio.Event(), asyncio.Event()
        inspections, launches = [], []
        def delayed_recovery(run, root):
            inspections.append(run['attempt_id'])
            entered.set()
            assert release.wait(5)
            return {'available': True, 'actions': [], 'checks': [], 'schedule_id': run['schedule_id']}
        async def factory(path):
            launches.append(json.loads(path.read_text()))
            launch_entered.set()
            await launch_release.wait()
            return Worker()
        monkeypatch.setattr(mission_runs, '_recovery', delayed_recovery)
        monkeypatch.setattr(mission_runs, '_sequence_coordination', lambda *_: {'available': False, 'assignments': []})
        observer = MissionRunService(tmp_path / 'runs', lambda _: pytest.fail('Observer must never launch'))
        resumer = MissionRunService(tmp_path / 'runs', factory)
        poll = asyncio.create_task(observer.dispatch('run_status', {'run_id': rid}, **kw))
        resuming = None
        try:
            for _ in range(100):
                if entered.is_set():
                    break
                await asyncio.sleep(.005)
            assert entered.is_set()
            resuming = asyncio.create_task(resumer.dispatch('run_resume', {**payload, 'run_id': rid, 'request_id': 'resume', 'note': 'Reviewed retained work'}, **kw))
            await asyncio.sleep(.05)
            assert not launches and not resuming.done()  # waiting asynchronously for the inspection fence
            release.set()
            await poll
            await asyncio.wait_for(launch_entered.wait(), 2)
            # Persisted starting status protects another host even before PID/marker refresh.
            observed = await observer.dispatch('run_status', {'run_id': rid}, **kw)
            assert observed['status'] == 'starting'
            assert not observed['run']['recovery']['available']
            assert len(inspections) == 1
            launch_release.set()
            resumed = await resuming
            assert resumed['status'] == 'starting' and len(launches) == 1
            assert launches[0]['resume']['schedule_id'] == 'saved-schedule'
        finally:
            release.set()
            launch_release.set()
            if resuming is not None:
                await asyncio.gather(resuming, return_exceptions=True)
            await asyncio.gather(poll, return_exceptions=True)
            await observer.close()
            await resumer.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('marker', [None, {'pid': 123, 'proc_start_ticks': None}])
def test_foreign_unknown_owner_cannot_trigger_journal_reads(tmp_path, setup, monkeypatch, marker):
    from pathlib import Path
    from dream.core import run_state
    async def scenario():
        workspace, payload = setup
        worker = Worker()
        first = MissionRunService(tmp_path / 'runs', lambda _: worker)
        kw = {'workspace': workspace, 'session_id': 'chat'}
        preview = await first.dispatch('run_preview', payload, **kw)
        start = await first.dispatch('run_start', {**payload, 'request_id': 'start', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}, **kw)
        rid = start['run_id']
        worker.queue.put_nowait(None)
        await first.readers[rid]
        with first._transaction() as conn:
            saved = first._load(conn, rid, str(workspace))
            saved['schedule_id'] = 'retained-schedule'
            first._save(conn, saved)
        if marker is not None:
            (Path(start['run']['execution_workspace']).parent / 'state' / 'worker-owner.json').write_text(json.dumps(marker))
        second = MissionRunService(tmp_path / 'runs', lambda _: pytest.fail('No launch authorized'))
        monkeypatch.setattr(run_state, 'inspect_run', lambda *_: pytest.fail('Unknown foreign owner must not cause any journal reads'))
        try:
            observed = await second.dispatch('run_status', {'run_id': rid}, **kw)
            assert observed['status'] == 'needs_attention'
            assert not observed['run']['recovery']['available']
            assert 'unknown' in observed['run']['recovery']['reason']
            assert not observed['run']['capabilities']['resume']
        finally:
            await second.close()
            await first.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('status,live', [('starting', False), ('running', True), ('needs_attention', True)])
def test_foreign_swarm_resume_rejects_before_any_child_inspection(tmp_path, setup, monkeypatch, status, live):
    import os
    from dream import mission_runs, mission_workspaces
    from dream.core import run_state
    from dream.mission_swarm_store import SwarmStore
    async def scenario():
        workspace, payload = setup
        payload = {**payload, 'options': {**payload['options'], 'strategy': 'swarm'}}
        first = MissionRunService(tmp_path / 'runs', lambda _: Worker())
        kw = {'workspace': workspace, 'session_id': 'chat'}
        preview = await first.dispatch('run_preview', payload, **kw)
        start = await first.dispatch('run_start', {**payload, 'request_id': 'start', 'preview_id': preview['preview_id'], 'plan_sha256': preview['plan_sha256']}, **kw)
        rid = start['run_id']
        with first._transaction() as conn:
            saved = first._load(conn, rid, str(workspace))
            saved.update(status=status, schedule_id=rid, pid=os.getpid() if live else 2147483647,
                         proc_start_ticks=mission_runs._process_ticks(os.getpid()) if live else '1')
            first._save(conn, saved)
        second = MissionRunService(tmp_path / 'runs', lambda _: pytest.fail('Foreign coordinator must not launch'))
        monkeypatch.setattr(run_state, 'inspect_run', lambda *_: pytest.fail('Rejected Resume must not read journals'))
        monkeypatch.setattr(SwarmStore, 'recovery', lambda *args, **kwargs: pytest.fail('Rejected Resume must not inspect child recovery'))
        monkeypatch.setattr(mission_runs, '_worker_lease', lambda *_: pytest.fail('Rejected Resume must not acquire a runtime worker lease'))
        command = {**payload, 'run_id': rid, 'request_id': 'foreign-resume', 'note': 'Review'}
        try:
            with pytest.raises(MissionConflict):
                await second.dispatch('run_resume', command, **kw)
            # A duplicate request returns its committed receipt before any state/read admission.
            committed = {'run_id': rid, 'status': 'starting', 'recorded': True}
            with first._transaction() as conn:
                conn.execute('INSERT INTO requests VALUES(?,?,?,?)', (str(workspace), command['request_id'],
                    mission_workspaces.digest({'action': 'resume', 'payload': command}), json.dumps(committed)))
            assert await second.dispatch('run_resume', command, **kw) == committed
        finally:
            await second.close()
            await first.close()
    asyncio.run(scenario())
