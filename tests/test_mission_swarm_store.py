"""Store boundary tests use opaque injected child proof validation; no models run."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path

import pytest

from dream import mission_workspaces as files
from dream.mission_runs import _process_ticks
from dream.mission_swarm_store import SwarmStore, verify_swarm_completion_evidence
from dream.missions import MissionConflict, MissionError


def task(task_id, *, depends=(), paths=None, provider='codex'):
    return {'task_id': task_id, 'title': f'Task {task_id}', 'goal': 'Produce checked output',
            'contract': 'Observed file properties and independent review', 'depends_on': list(depends),
            'owner': '', 'allowed_paths': paths or [f'file-{task_id}'],
            'acceptance': [{'path': (paths or [f'file-{task_id}'])[0], 'min_bytes': 1}], 'commands': [],
            'worker': {'provider': provider, 'model': 'fixture', 'profile': 'balanced', 'effort': 'medium', 'runtime_profile': {}}}


def initialize(tmp_path, tasks=None, *, maximum=64, seconds=3600, clock=None, concurrency=2, provider_limit=1, captains=None, verifier=None):
    workspace = tmp_path / 'execution'
    workspace.mkdir()
    (workspace / 'shared').write_text('baseline')
    state = tmp_path / 'state'
    state.mkdir()
    attempt = 'a' * 32
    (state / 'admission.json').write_text(json.dumps({'attempt_id': attempt, 'admitted': True}))
    manifest = {'version': 1, 'run_id': 'p' * 32, 'mission_id': 'm' * 32, 'origin_workspace': str(tmp_path / 'origin'),
                'execution_workspace': str(workspace), 'state_dir': str(state), 'attempt_id': attempt,
                'source_digest': files.scan(workspace)['source_digest'],
                'plan': {'goal': 'Mission', 'acceptance': 'Checked', 'decisions': 'Keep originals', 'tasks': tasks or [task(1), task(2)]},
                'options': {'strategy': 'swarm', 'concurrency': concurrency, 'per_provider_limit': provider_limit,
                            'provider': 'codex', 'model': 'fixture', 'profile': 'balanced', 'effort': 'medium',
                            'mode': 'accept-edits', 'runtime_profile': {}, 'captains': captains or [],
                            'limits': {'max_dispatches': maximum, 'max_wall_seconds': seconds}}}
    (tmp_path / 'origin').mkdir()
    store = SwarmStore(state, clock=clock, verifier=verifier or (lambda *_: True))
    store.create(manifest)
    return store, manifest


def result():
    return {'status': 'done', 'accepted': True, 'schedule_id': 'fixture-schedule',
            'completion_evidence': {'fixture': True}, 'assessment': 'Reviewed the accepted team deliverables.'}


def deliver(store, claim, path, value):
    target = Path(claim['workspace']) / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(value)
    frozen = store.freeze_delivery(claim['claim_token'], result())
    store.accept_delivery(claim['claim_token'], frozen)
    return frozen


def test_atomic_claim_and_provider_caps(tmp_path):
    store, _ = initialize(tmp_path, [task(1), task(2), task(3, provider='gemini')])
    with ThreadPoolExecutor(max_workers=8) as workers:
        outcomes = list(workers.map(lambda _: store.reserve_task(1), range(8)))
    assert sum(c is not None for c in outcomes) == 1
    assert store.reserve_task(2) is None  # same provider's configured one-session limit
    assert store.reserve_task(3) is not None
    assert store.snapshot()['active_workers'] == 2


def test_dispatch_budget_idempotence_deadline_and_parent_revocation(tmp_path):
    clock = [100.0]
    store, manifest = initialize(tmp_path, maximum=2, seconds=10, clock=lambda: clock[0])
    claim = store.reserve_task(1)
    one = store.grant_dispatch(claim['claim_token'], 'worker', 'request-one')
    assert store.grant_dispatch(claim['claim_token'], 'worker', 'request-one') == one
    with pytest.raises(MissionConflict):
        store.grant_dispatch(claim['claim_token'], 'review', 'request-one')
    store.grant_dispatch(claim['claim_token'], 'review', 'request-two')
    with pytest.raises(MissionConflict, match='budget'):
        store.grant_dispatch(claim['claim_token'], 'worker')
    clock[0] = 111
    store.create(manifest)
    assert store.snapshot()['deadline'] == 110
    with pytest.raises(MissionConflict, match='deadline'):
        store.validate_claim(claim['claim_token'])
    clock[0] = 101
    (Path(manifest['state_dir']) / 'admission.json').write_text(json.dumps({'attempt_id': manifest['attempt_id'], 'admitted': False}))
    with pytest.raises(MissionConflict, match='revoked'):
        store.validate_claim(claim['claim_token'])


def test_frozen_dependency_chain_and_late_generation_refusal(tmp_path):
    # Deliberately reverse numeric IDs: persisted JSON key sorting cannot reorder dependencies.
    store, _ = initialize(tmp_path, [task(30, paths=['shared']), task(20, depends=[30], paths=['shared']), task(10, depends=[20], paths=['shared'])])
    assert store.reserve_task(10) is None
    first = store.reserve_task(30)
    deliver(store, first, 'shared', 'first checked')
    second = store.reserve_task(20)
    assert (Path(second['workspace']) / 'shared').read_text() == 'first checked'
    deliver(store, second, 'shared', 'second checked')
    last = store.reserve_task(10)
    assert set(last['dependency_receipts']) == {'30', '20'}
    assert (Path(last['workspace']) / 'shared').read_text() == 'second checked'
    store.finish_attempt(last['claim_token'], 'needs_attention', {'reason': 'Interrupted before actions'})
    store.retry_task(10, 'Reviewed interruption; start a fresh bounded attempt.')
    replacement = store.reserve_task(10)
    assert replacement['generation'] == last['generation'] + 1
    assert replacement['workspace'] != last['workspace']
    with pytest.raises(MissionConflict, match='stale'):
        store.grant_dispatch(last['claim_token'], 'worker')
    with pytest.raises(MissionConflict, match='stale'):
        store.freeze_delivery(last['claim_token'], result())


def test_frozen_bundles_never_inherit_later_worker_edits(tmp_path):
    store, _ = initialize(tmp_path, [task(1, paths=['shared']), task(2, depends=[1], paths=['file-2'])])
    first = store.reserve_task(1)
    bundle = deliver(store, first, 'shared', 'accepted bytes')
    (Path(first['workspace']) / 'shared').write_text('later mutable edit')
    second = store.reserve_task(2)
    assert (Path(second['workspace']) / 'shared').read_text() == 'accepted bytes'
    store.finish_attempt(second['claim_token'], 'needs_attention')
    store.retry_task(2, 'Test corrupted frozen delivery must fail closed.')
    frozen = Path(bundle['files_dir']) / 'shared'
    frozen.chmod(0o600)
    frozen.write_text('tampered bundle')
    with pytest.raises(MissionConflict, match='Frozen'):
        store.reserve_task(2)


def test_independent_path_conflict_and_missing_proof_fail_closed(tmp_path):
    store, _ = initialize(tmp_path, [task(1, paths=['shared']), task(2, paths=['shared'])])
    first = store.reserve_task(1)
    assert store.reserve_task(2) is None
    deliver(store, first, 'shared', 'one')
    second = store.reserve_task(2)
    (Path(second['workspace']) / 'shared').write_text('two')
    bundle = store.freeze_delivery(second['claim_token'], result())
    with pytest.raises(MissionConflict, match='conflicting'):
        store.accept_delivery(second['claim_token'], bundle)
    store.verifier = lambda *_: False
    with pytest.raises(MissionConflict, match='proof'):
        store.freeze_delivery(second['claim_token'], result())


def test_captain_read_only_final_coverage_and_forged_parent_proof(tmp_path):
    captain = {'id': 'team', 'task_ids': [1, 2], 'provider': 'gemini', 'model': 'fixture',
               'profile': 'balanced', 'effort': 'medium', 'runtime_profile': {}}
    store, manifest = initialize(tmp_path, captains=[captain])
    for tid in (1, 2):
        deliver(store, store.reserve_task(tid), f'file-{tid}', f'checked {tid}')
    with pytest.raises(MissionConflict, match='captain'):
        store.stage_final('final-0', [1, 2])
    assessment = store.reserve_captain('team')
    original = (Path(assessment['workspace']) / 'shared').read_text()
    (Path(assessment['workspace']) / 'shared').write_text('not readonly')
    with pytest.raises(MissionConflict, match='Read-only'):
        store.accept_assessment(assessment['claim_token'], result())
    (Path(assessment['workspace']) / 'shared').write_text(original)
    store.accept_assessment(assessment['claim_token'], result())
    first_final = store.stage_final('final-0', [1])
    assert first_final['workspace'] == manifest['execution_workspace']
    assert (Path(first_final['workspace']) / 'file-2').read_text() == 'checked 2'
    store.accept_final(first_final['claim_token'], result())
    with pytest.raises(MissionConflict, match='every original task'):
        store.completion_evidence()
    second_final = store.stage_final('final-1', [2])
    store.accept_final(second_final['claim_token'], result())
    evidence = store.completion_evidence()
    assert evidence['strategy'] == 'swarm'
    assert verify_swarm_completion_evidence(manifest['state_dir'], evidence) is False  # fixture proofs cannot cross the real verifier
    (Path(manifest['execution_workspace']) / 'file-1').write_text('unchecked')
    with pytest.raises(MissionConflict, match='Combined'):
        store.completion_evidence()


def test_resume_requires_free_child_lease_and_preserves_budget(tmp_path):
    store, manifest = initialize(tmp_path)
    claim = store.reserve_task(1)
    store.grant_dispatch(claim['claim_token'], 'worker')
    store.finish_attempt(claim['claim_token'], 'needs_attention')
    recovery = {'schedule_id': 'saved-schedule', 'note': 'Reviewed saved effects and pending check IDs.',
                'reconciled_actions': {}, 'reconciled_checks': {}}
    lock = (Path(claim['state_dir']) / '.worker.lock').open('w')
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    with pytest.raises(MissionConflict, match='lease'):
        store.resume_claim(claim['claim_token'], recovery)
    lock.close()
    marker = Path(claim['state_dir']) / 'worker-owner.json'
    marker.write_text(json.dumps({'pid': os.getpid(), 'proc_start_ticks': _process_ticks(os.getpid())}))
    with pytest.raises(MissionConflict, match='alive'):
        store.resume_claim(claim['claim_token'], recovery)
    marker.unlink()
    resumed = store.resume_claim(claim['claim_token'], recovery)
    assert resumed['claim_token'] == claim['claim_token']
    assert resumed['generation'] == claim['generation']
    assert resumed['workspace'] == claim['workspace']
    assert store.snapshot()['dispatches'] == 1
    store.create(manifest)
    assert store.snapshot()['dispatches'] == 1


def test_hundred_task_public_transport_is_bounded_and_cycles_rejected(tmp_path):
    tasks = [task(i) for i in range(1, 101)]
    store, _ = initialize(tmp_path, tasks, maximum=512)
    public = store.snapshot()
    assert len(public['assignments']) == 100
    assert len(json.dumps(public).encode()) < 60000
    assert 'runtime_profile' not in json.dumps(public)
    cyclic = tmp_path / 'cycle'
    cyclic.mkdir()
    with pytest.raises(MissionError, match='cycle'):
        initialize(cyclic, [task(1, depends=[2]), task(2, depends=[1])])


def test_existing_child_writer_and_proof_reader_have_distinct_authority(tmp_path):
    store, manifest = initialize(tmp_path)
    claim = store.reserve_task(1)
    child = SwarmStore(manifest['state_dir'], create=False)
    assert child.grant_dispatch(claim['claim_token'], 'worker')['remaining'] == 63
    reader = SwarmStore(manifest['state_dir'], create=False, readonly=True)
    assert reader.snapshot()['dispatches'] == 1
    with pytest.raises(MissionError, match='read-only'):
        reader.grant_dispatch(claim['claim_token'], 'review')
    with pytest.raises(MissionError, match='initialize'):
        SwarmStore(tmp_path / 'nonexistent', readonly=True)
    assert not (tmp_path / 'nonexistent').exists()


def test_mailbox_attribution_idempotency_paging_and_scope(tmp_path):
    store, manifest = initialize(tmp_path, [task(1), task(2, provider='gemini'), task(3)], concurrency=3, provider_limit=2)
    sender, recipient = store.reserve_task(1), store.reserve_task(2)
    token = sender['claim_token']
    message = store.send_message(token, 2, 'Change suggestion', 'one')
    assert store.send_message(token, 2, 'Change suggestion', 'one') == message
    assert message['sender_claim'] == token and message['provider'] == 'codex'
    assert message['parent_run_id'] == manifest['run_id'] and message['authority'] == 'advisory'
    with pytest.raises(MissionConflict, match='different content'):
        store.send_message(token, 2, 'Changed', 'one')
    with pytest.raises(MissionError):
        store.send_message(token, 999, 'Unknown task', 'unknown')
    with pytest.raises(MissionError):
        store.send_message(token, 2, 'x' * 4097, 'large')
    for i in range(12):
        store.send_message(token, 2, 'x' * 4096, f'large-{i}')
    page = store.read_messages(recipient['claim_token'])
    assert page['has_more'] and len(json.dumps(page).encode()) < 25000
    rest = store.read_messages(recipient['claim_token'], page['next_sequence'])
    assert rest['messages'][0]['sequence'] > page['next_sequence']
    assert not store.read_messages(token)['messages']  # cannot read another task's inbox
    context = store.list_team_context(token)
    assert context['decisions'] == 'Keep originals'
    assert context['your_claim']['generation'] == 1
    foreign_root = tmp_path / 'foreign'
    foreign_root.mkdir()
    foreign, _ = initialize(foreign_root)
    with pytest.raises(MissionError):
        foreign.send_message(token, 1, 'Cross mission', 'cross')
    deliver(store, recipient, 'file-2', 'complete')
    with pytest.raises(MissionConflict, match='closed'):
        store.send_message(token, 2, 'Restart', 'closed')
    store.finish_attempt(token, 'needs_attention', {})
    with pytest.raises(MissionConflict):
        store.send_message(token, 3, 'Stale', 'stale')


def test_mailbox_quotas_and_captain_target_scope(tmp_path):
    captain = {'id': 'team', 'task_ids': [1], 'provider': 'codex', 'model': 'fixture', 'profile': 'balanced', 'effort': 'medium', 'runtime_profile': {}}
    store, _ = initialize(tmp_path, [task(i, provider='gemini' if i % 2 == 0 else 'codex') for i in range(1, 7)], concurrency=4, provider_limit=4, captains=[captain])
    first, second = store.reserve_task(1), store.reserve_task(2)
    for i in range(32):
        store.send_message(first['claim_token'], 3, 'Message', f'{i}')
    with pytest.raises(MissionConflict, match='Sender'):
        store.send_message(first['claim_token'], 4, 'Exhausted sender', 'exhausted')
    with pytest.raises(MissionConflict, match='unread'):
        store.send_message(second['claim_token'], 3, 'Full inbox', 'full')
    deliver(store, first, 'file-1', 'complete')
    cap = store.reserve_captain('team')
    assert cap is not None
    with pytest.raises(MissionConflict, match='assigned team'):
        store.send_message(cap['claim_token'], 2, 'Outside team', 'outside')
    assert {t['task_id'] for t in store.list_team_context(cap['claim_token'])['tasks']} == {1}


def test_full_workspace_scope_conflicts_and_delivery(tmp_path):
    store, _ = initialize(tmp_path, [task(1, paths=['.']), task(2, provider='gemini')])
    whole = store.reserve_task(1)
    assert store.reserve_task(2) is None
    deliver(store, whole, 'anywhere.txt', 'checked output')
    assert store.snapshot()['assignments'][0]['checked']


def test_recovery_reads_actual_child_ledger_and_clears_completed_uncertainty(tmp_path):
    from dream.core.run_state import RunState
    from dream.mission_runs import _recovery
    store, manifest = initialize(tmp_path)
    claim = store.reserve_task(1)
    state = Path(claim['state_dir'])
    (state / 'worker-owner.json').write_text(json.dumps({'pid': 2147483647, 'proc_start_ticks': '1'}))
    (state / '.worker.lock').touch()
    assert not store.recovery()['available']
    base = Path(claim['state_dir']) / 'schedules'
    child = RunState(base / 'children')
    child.record('interrupted-check', phase_check={'id': 'check-one', 'status': 'started', 'check_name': 'actual check', 'check_version': 'v1'})
    child.close()
    schedule = RunState(base)
    schedule.record('checkpoint', phase_schedule={'cursor': 0, 'phases': [{'run_id': child.run_id}], 'dispatches': 1, 'deadline': store.snapshot()['deadline']})
    schedule.close()
    recovered = store.recovery()
    assert recovered['available']
    exact = claim['claim_token'] + ':check-one'
    assert recovered['unfinished_checks'][exact]['id'] == 'check-one'
    # _recovery uses the canonical run directory; place only a descriptor path alias in this fixture.
    run = {'run_id': tmp_path.name, 'schedule_id': None, 'options': {'strategy': 'swarm'}}
    visible = _recovery(run, tmp_path.parent)
    assert visible['checks'][0]['id'] == exact
    assert visible['checks'][0]['task_id'] == 1
    schedule = RunState(base, schedule.run_id)
    schedule.record('finished', phase_schedule={'cursor': 1, 'phases': [{'run_id': child.run_id}], 'dispatches': 2, 'deadline': store.snapshot()['deadline']})
    schedule.close()
    assert not store.recovery()['unfinished_checks']


def test_team_context_pages_all_hundred_tasks(tmp_path):
    store, _ = initialize(tmp_path, [task(i) for i in range(1, 101)], maximum=512)
    claim = store.reserve_task(1)
    cursor, observed = 0, []
    while True:
        page = store.list_team_context(claim['claim_token'], cursor)
        observed.extend(task['task_id'] for task in page['tasks'])
        if not page['has_more']:
            break
        cursor = page['next_task_id']
    assert observed == list(range(1, 101))
    with pytest.raises(MissionError):
        store.list_team_context(claim['claim_token'], -1)


def test_global_mailbox_quota_cannot_be_bypassed_by_new_sender(tmp_path):
    store, _ = initialize(tmp_path, [task(i) for i in range(1, 10)])
    for tid in range(1, 5):
        claim = store.reserve_task(tid)
        for number in range(32):
            store.send_message(claim['claim_token'], tid + 5, 'bounded', str(number))
        store.finish_attempt(claim['claim_token'], 'needs_attention', {})
    last = store.reserve_task(5)
    with pytest.raises(MissionConflict, match='Mission message quota'):
        store.send_message(last['claim_token'], 6, 'too many', 'extra')


def test_delivery_revocation_and_frozen_byte_tampering_refused(tmp_path):
    store, manifest = initialize(tmp_path)
    claim = store.reserve_task(1)
    (Path(claim['workspace']) / 'file-1').write_text('checked')
    bundle = store.freeze_delivery(claim['claim_token'], result())
    frozen = Path(bundle['files_dir']) / 'file-1'
    frozen.chmod(0o600)
    frozen.write_text('tampered')
    with pytest.raises(MissionConflict, match='Frozen output changed'):
        store.accept_delivery(claim['claim_token'], bundle)
    (Path(manifest['state_dir']) / 'admission.json').write_text(json.dumps({'attempt_id': manifest['attempt_id'], 'admitted': False}))
    with pytest.raises(MissionConflict, match='revoked'):
        store.freeze_delivery(claim['claim_token'], result())
    with pytest.raises(MissionConflict, match='revoked'):
        store.accept_delivery(claim['claim_token'], bundle)


def test_registry_creation_does_not_follow_parent_symlink(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    (tmp_path / 'link').symlink_to(outside)
    with pytest.raises(OSError):
        SwarmStore(tmp_path / 'link' / 'new-state')
    assert not (outside / 'new-state').exists()


def test_team_context_unicode_payload_has_explicit_bounded_excerpts(tmp_path):
    tasks = [task(i) for i in range(1, 101)]
    for item in tasks:
        item['title'] = '\U0001f31f' * 200
    store, _ = initialize(tmp_path, tasks, maximum=512)
    with store._tx() as conn:
        manifest = store._meta(conn, 'manifest')
        manifest['plan'].update(goal='\U0001f31f' * 8000, acceptance='\U0001f31f' * 8000, decisions='\U0001f31f' * 8000)
        store._set(conn, 'manifest', manifest)
    claim = store.reserve_task(1)
    page = store.list_team_context(claim['claim_token'])
    assert all(page['mission_context_truncated'].values())
    assert all(task['title_truncated'] for task in page['tasks'])
    assert len(json.dumps(page).encode()) < 60000


def test_recovery_transport_refuses_over_capacity_without_partial_ids():
    from copy import deepcopy
    from dream.mission_swarm_store import bounded_recovery
    children, actions, checks = [], {}, {}
    for child_number in range(100):
        token = f'{child_number:032x}'
        unresolved = {f'action-{number}': {'id': f'action-{number}', 'tool': 'run_bash', 'disposition': 'unknown', 'arguments_sha256': 'a' * 64} for number in range(128)}
        children.append({'claim_token': token, 'actor_id': f'task-{child_number}', 'task_id': child_number + 1, 'status': 'needs_attention',
                         'recovery': {'schedule_id': 'schedule-' + token, 'unresolved_actions': unresolved, 'unfinished_check': {'id': 'check', 'status': 'started'}}})
        actions.update({token + ':' + key: value for key, value in unresolved.items()})
        checks[token + ':check'] = {'id': 'check', 'status': 'started', 'check_name': 'test', 'check_version': 'v1'}
    raw = {'available': True, 'reason': '', 'schedule_id': 'parent', 'children': children, 'unresolved_actions': actions,
           'unfinished_checks': checks, 'dispatches': 100, 'deadline': 10000}
    original = deepcopy(raw)
    public = bounded_recovery(raw)
    assert raw == original  # no rewriting durable/trusted evidence
    assert not public['available'] and public['reconciliation_capacity_exceeded']
    assert public['required_counts'] == {'children': 100, 'actions': 12800, 'checks': 100}
    assert public['unresolved_actions'] == {} and public['unfinished_checks'] == {}
    assert public['children_truncated'] and 'No partial ID list' in public['reason']
    frame = {'kind': 'result', 'run_id': 'p' * 32, 'seq': 100, 'data': {'status': 'needs_attention', 'accepted': False, 'recovery': public}}
    assert len(json.dumps(frame).encode()) < 65536


def test_recovery_transport_keeps_exact_ids_and_sanitizes_metadata():
    from dream.mission_swarm_store import bounded_recovery
    identity = 'a' * 32 + ':actual-action'
    raw = {'available': True, 'reason': '', 'schedule_id': 'parent', 'children': [],
           'unresolved_actions': {identity: {'id': 'actual-action', 'tool': 'read_file', 'disposition': 'unknown', 'unexpected_payload': 'x' * 100000}},
           'unfinished_checks': {}, 'dispatches': 1, 'deadline': 10000}
    public = bounded_recovery(raw)
    assert public['available']
    assert set(public['unresolved_actions']) == {identity}
    assert 'unexpected_payload' not in public['unresolved_actions'][identity]
    assert len(json.dumps(public)) < 24000
    # Byte capacity also fails closed even below the ID-count ceiling.
    raw['unresolved_actions'] = {f'{number:032x}:action': {'id': 'action', 'tool': '\U0001f31f' * 300, 'disposition': 'unknown'} for number in range(20)}
    large = bounded_recovery(raw)
    assert not large['available'] and large['required_counts']['actions'] == 20
    assert large['unresolved_actions'] == {}


def test_live_child_poll_never_obtains_a_journal_shared_lock(tmp_path, monkeypatch):
    from dream.core import run_state
    store, _ = initialize(tmp_path)
    claim = store.reserve_task(1)
    state = Path(claim['state_dir'])
    (state / 'worker-owner.json').write_text(json.dumps({'pid': os.getpid(), 'proc_start_ticks': _process_ticks(os.getpid())}))
    (state / '.worker.lock').touch()
    journal = run_state.RunState(state / 'schedules')
    journal.record('worker-awaiting-admission', phase_schedule={'cursor': 0, 'phases': [], 'dispatches': 0, 'deadline': 1000})
    identity = journal.run_id
    journal.close()
    def forbidden(*args, **kwargs):
        raise AssertionError('A live child journal must not be opened by recovery polling')
    monkeypatch.setattr(run_state, 'inspect_run', forbidden)
    recovered = store.recovery()
    assert not recovered['available']
    assert 'live' in recovered['children'][0]['recovery']['inspection_reason']
    # Admission still obtains EX; polling never inserted a conflicting SH lock.
    admitted = run_state.RunState(state / 'schedules', identity)
    admitted.close()
    # A stale/dead marker is also insufficient while the process lease is held.
    (state / 'worker-owner.json').write_text(json.dumps({'pid': 2147483647, 'proc_start_ticks': '1'}))
    fd = os.open(state / '.worker.lock', os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert not store.recovery()['available']
    finally:
        os.close(fd)


def test_unknown_child_owner_is_not_assumed_dead_for_inspection(tmp_path, monkeypatch):
    from dream.core import run_state
    store, _ = initialize(tmp_path)
    store.reserve_task(1)
    monkeypatch.setattr(run_state, 'inspect_run', lambda *_: pytest.fail('Unknown owner must not be inspected'))
    recovered = store.recovery()
    assert not recovered['available']
    assert 'unknown' in recovered['children'][0]['recovery']['inspection_reason']


def test_short_storage_contention_waits_before_atomic_claim(tmp_path):
    import sqlite3
    import threading
    import time
    store, _ = initialize(tmp_path)
    blocker = sqlite3.connect(store.db, check_same_thread=False)
    blocker.execute('BEGIN IMMEDIATE')
    released = threading.Event()

    def release():
        time.sleep(.2)
        blocker.rollback()
        blocker.close()
        released.set()

    thread = threading.Thread(target=release)
    thread.start()
    try:
        claim = store.reserve_task(1)
        assert claim is not None
        assert released.wait(timeout=2)
        assert store.reserve_task(1) is None
    finally:
        thread.join(timeout=3)
