"""Mission persistence and transactional boundaries against real SQLite."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from dream.memory.store import MemoryStore
from dream.memory.tasks import TaskStore
from dream.missions import MissionConflict, MissionError, MissionService


@pytest.fixture
def svc(tmp_path):
    return MissionService(tmp_path / 'workspace', tmp_path / 'memory.sqlite')


def create(svc):
    return svc.mutate('create', {'title': 'Release', 'goal': 'Deliver a reviewed change',
                               'acceptance': 'Tests observed', 'decisions': 'Keep compatibility'})


def edit(svc, mission, action, **kwargs):
    return svc.mutate(action, {'mission_id': mission['id'], 'expected_revision': mission['revision'], **kwargs})


def external(svc):
    store = MemoryStore(svc.db_path)
    store.project = svc.project
    return store, TaskStore(store)


def test_persistence_and_model_edits_invalidate_revision(svc):
    mission = create(svc)
    mission = edit(svc, mission, 'task_add', title='Build', owner='Builder', deliverable='Working change')
    reopened = MissionService(svc.workspace, svc.db_path)
    assert reopened.detail(mission['id']) == mission
    store, tasks = external(svc)
    try:
        tasks.update(mission['tasks'][0]['id'], notes='Agent observed progress')
    finally:
        store.close()
    assert reopened.detail(mission['id'])['tasks'][0]['notes'] == 'Agent observed progress'
    with pytest.raises(MissionConflict):
        edit(svc, mission, 'update', title='Stale')
    assert reopened.list()[0]['revision'] != mission['revision']


def test_dependencies_cycles_and_order(svc):
    mission = create(svc)
    mission = edit(svc, mission, 'task_add', title='Build')
    first = mission['tasks'][0]['id']
    mission = edit(svc, mission, 'task_add', title='Review', depends_on=[first])
    second = mission['tasks'][1]['id']
    with pytest.raises(MissionError, match='dependencies'):
        edit(svc, mission, 'task_update', task_id=second, status='active')
    with pytest.raises(MissionError, match='cycle'):
        edit(svc, mission, 'task_update', task_id=first, depends_on=[second])
    with pytest.raises(MissionError):
        edit(svc, mission, 'task_update', task_id=first, depends_on=[first])
    mission = edit(svc, mission, 'task_update', task_id=first, status='done')
    assert mission['tasks'][0]['column'] == 'reported_done'
    mission = edit(svc, mission, 'task_update', task_id=second, status='active')
    mission = edit(svc, mission, 'task_order', task_ids=[second, first])
    assert [t['id'] for t in mission['tasks']] == [second, first]
    with pytest.raises(MissionError):
        edit(svc, mission, 'task_order', task_ids=[first, first])


def test_managed_done_requests_review_and_checked_projection(svc):
    mission = create(svc)
    store, tasks = external(svc)
    try:
        task = tasks._attach_managed('run-1', 'Managed goal', 'contract')
    finally:
        store.close()
    mission = edit(svc, mission, 'task_link', task_id=task['id'])
    mission = edit(svc, mission, 'task_update', task_id=task['id'], status='done')
    assert mission['tasks'][0]['column'] == 'review'
    assert mission['tasks'][0]['status'] == 'active'
    with pytest.raises(MissionError):
        edit(svc, mission, 'task_update', task_id=task['id'], managed_receipt='forged')
    store, tasks = external(svc)
    try:
        tasks._complete_managed(task['id'], run_id='run-1', contract='contract', revision=1,
                                project=svc.project, receipt_id='checked-receipt')
    finally:
        store.close()
    current = svc.detail(mission['id'])['tasks'][0]
    assert current['column'] == 'verified'
    assert current['completion_basis'] == 'checked_record'


def test_cross_scope_link_and_moved_task_never_discloses_content(svc, tmp_path):
    mission = create(svc)
    other = MissionService(tmp_path / 'other', svc.db_path)
    with pytest.raises(MissionError):
        other.detail(mission['id'])
    store, tasks = external(svc)
    try:
        foreign = tasks.add('Private other title', project=other.project)
    finally:
        store.close()
    with pytest.raises(MissionError):
        edit(svc, mission, 'task_link', task_id=foreign['id'])
    mission = edit(svc, mission, 'task_add', title='Move this')
    tid = mission['tasks'][0]['id']
    store, tasks = external(svc)
    try:
        tasks.update(tid, project=other.project, title='Private moved title')
    finally:
        store.close()
    current = svc.detail(mission['id'])
    assert current['tasks'][0]['unavailable']
    assert 'Private moved' not in str(current)
    assert current['revision'] != mission['revision']


def test_one_cas_writer_wins_and_retry_does_not_duplicate(svc):
    mission = create(svc)
    def add():
        try:
            return edit(svc, mission, 'task_add', title='One task')
        except MissionConflict:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: add(), range(2)))
    assert sum(r is not None for r in results) == 1
    assert len(svc.detail(mission['id'])['tasks']) == 1


def test_task_write_rollback_when_planning_validation_fails(svc):
    mission = create(svc)
    with pytest.raises(MissionError):
        edit(svc, mission, 'task_add', title='Do not leave orphan', depends_on=[999])
    store, tasks = external(svc)
    try:
        assert tasks.list(include_done=True) == []
    finally:
        store.close()
    assert svc.detail(mission['id'])['revision'] == mission['revision']


def test_handoff_actual_ids_planning_labels_and_stale_refusal(svc):
    mission = create(svc)
    mission = edit(svc, mission, 'task_add', title='Build', owner='Captain')
    brief = svc.handoff(mission['id'], mission['revision'])
    assert f"Task #{mission['tasks'][0]['id']}" in brief['text']
    assert 'Planning owners are labels' in brief['text']
    assert 'Tests observed' in brief['text']
    assert svc.detail(mission['id']) == mission
    with pytest.raises(MissionConflict):
        svc.handoff(mission['id'], 'stale')


@pytest.mark.parametrize('payload', [None, [], {'title': ''}, {'title': 'a', 'goal': 'b', 'oops': 1},
                                   {'title': 123, 'goal': 'b'}, {'title': 'a'*201, 'goal': 'b'}])
def test_invalid_create(svc, payload):
    with pytest.raises(MissionError):
        svc.mutate('create', payload)


def test_dependencies_cannot_cross_missions_or_keep_active_with_new_blocker(svc):
    one = edit(svc, create(svc), 'task_add', title='First mission')
    two = edit(svc, create(svc), 'task_add', title='Second mission')
    with pytest.raises(MissionError, match='belong'):
        edit(svc, two, 'task_update', task_id=two['tasks'][0]['id'], depends_on=[one['tasks'][0]['id']])
    one = edit(svc, one, 'task_add', title='Active task')
    active_id = one['tasks'][1]['id']
    one = edit(svc, one, 'task_update', task_id=active_id, status='active')
    with pytest.raises(MissionError, match='dependencies'):
        edit(svc, one, 'task_update', task_id=active_id, depends_on=[one['tasks'][0]['id']])
    assert svc.detail(one['id'])['revision'] == one['revision']


def test_managed_review_is_not_a_completed_dependency(svc):
    mission = create(svc)
    store, tasks = external(svc)
    try:
        task = tasks._attach_managed('run-dependency', 'Managed', 'contract')
    finally:
        store.close()
    mission = edit(svc, mission, 'task_link', task_id=task['id'])
    mission = edit(svc, mission, 'task_update', task_id=task['id'], status='done')
    mission = edit(svc, mission, 'task_add', title='Wait for checked work', depends_on=[task['id']])
    with pytest.raises(MissionError, match='dependencies'):
        edit(svc, mission, 'task_update', task_id=mission['tasks'][1]['id'], status='active')


def test_guard_before_commit_rolls_back_task_and_metadata(svc):
    mission = create(svc)
    calls = 0
    def guard():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise MissionConflict('Changed session')
    with pytest.raises(MissionConflict):
        svc.mutate('task_add', {'mission_id': mission['id'], 'expected_revision': mission['revision'],
                               'title': 'Must roll back'}, guard=guard)
    assert svc.detail(mission['id']) == mission
    store, tasks = external(svc)
    try:
        assert tasks.list(include_done=True) == []
    finally:
        store.close()


def test_create_request_id_retries_are_idempotent_and_scoped(svc, tmp_path):
    payload = {'request_id': 'f1920454-4c26-4c34-a53e-648fc280e098', 'title': 'Mission', 'goal': 'Goal'}
    first = svc.mutate('create', payload)
    reopened = MissionService(svc.workspace, svc.db_path)
    assert reopened.mutate('create', payload) == first
    assert len(reopened.list()) == 1
    with pytest.raises(MissionConflict, match='request'):
        reopened.mutate('create', {**payload, 'goal': 'Changed goal'})
    other = MissionService(tmp_path / 'another', svc.db_path)
    assert other.mutate('create', payload)['id'] != first['id']
    changed = edit(svc, first, 'update', title='Updated mission')
    assert svc.mutate('create', payload) == changed


def test_concurrent_create_request_id_commits_once(svc):
    payload = {'request_id': 'f1920454-4c26-4c34-a53e-648fc280e098', 'title': 'Mission', 'goal': 'Goal'}
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: svc.mutate('create', payload), range(2)))
    assert results[0]['id'] == results[1]['id']
    assert len(svc.list()) == 1


@pytest.mark.parametrize('request_id', ['', None, 123, 'invalid', 'f'*32])
def test_create_invalid_request_id_refused(svc, request_id):
    with pytest.raises(MissionError, match='request_id'):
        svc.mutate('create', {'request_id': request_id, 'title': 'Mission', 'goal': 'Goal'})
    assert svc.list() == []


def test_large_handoff_preserves_all_ids_and_complete_mission_context(svc):
    fields = {'title': 'Long mission', 'goal': 'g'*8000,
              'acceptance': 'a'*8000, 'decisions': 'd'*8000}
    mission = svc.mutate('create', fields)
    for number in range(100):
        mission = edit(svc, mission, 'task_add', title=f'Task {number} ' + 't'*180,
                       notes='n'*4000, owner='Planner', deliverable='v'*2000)
    brief = svc.handoff(mission['id'], mission['revision'])
    assert brief['compact'] is True
    assert len(brief['text']) < 45000
    for field in ('goal', 'acceptance', 'decisions'):
        assert fields[field] in brief['text']
    for task in mission['tasks']:
        assert f"Task #{task['id']}:" in brief['text']
    assert 'omitted' in brief['text']
    assert 'mission_read' in brief['text'] and 'offset' in brief['text'] and 'limit' in brief['text']
    assert svc.detail(mission['id'])['tasks'][0]['notes'] == 'n'*4000


def test_pre_idempotency_schema_upgrades_without_changing_saved_mission(svc):
    mission = create(svc)
    store, _ = external(svc)
    try:
        # Synthetic prior-version database: missions/tasks exist, request table does not.
        store._conn.execute('DROP TABLE lucid_mission_requests')
        store._conn.commit()
    finally:
        store.close()
    assert MissionService(svc.workspace, svc.db_path).detail(mission['id']) == mission
    payload = {'request_id': 'f1920454-4c26-4c34-a53e-648fc280e098', 'title': 'New', 'goal': 'Goal'}
    added = svc.mutate('create', payload)
    assert svc.mutate('create', payload)['id'] == added['id']
    assert len(svc.list()) == 2
