"""Actual model-tool access to the same saved Lucid mission, without inference."""
import pytest

from dream import config
from dream.core import policy
from dream.memory.project import project_key
from dream.memory.store import MemoryStore
from dream.memory.tasks import TaskStore
from dream.tools import context as tool_context
from dream.tools.context import ToolContext, set_context


@pytest.fixture
def mission_context(tmp_path):
    workspace = tmp_path / "repository"
    workspace.mkdir()
    store = MemoryStore(config.DB_PATH)
    store.project = project_key(workspace)
    tasks = TaskStore(store)
    set_context(ToolContext(store=store, working=None, browser=None,
                            session_id="mission-tools", workspace=workspace, tasks=tasks))
    yield workspace, store, tasks
    tool_context._CTX = None
    store.close()


@pytest.mark.asyncio
async def test_model_can_find_and_read_the_saved_owner_mission(mission_context):
    from dream.missions import MissionService
    from dream.tools.task_tools import mission_list, mission_read
    workspace, store, tasks = mission_context
    service = MissionService(workspace, db_path=store.db_path)
    mission = service.mutate("create", {"title": "Release review", "goal": "Ship reviewed output",
                                       "acceptance": "Observed checks pass", "decisions": "Preserve the public API"})
    mission = service.mutate("task_add", {"mission_id": mission["id"], "expected_revision": mission["revision"],
                                          "title": "Check behavior", "owner": "Reviewer", "deliverable": "Check report"})
    listed = await mission_list.handler({})
    assert not listed.get("is_error")
    assert "Release review" in listed["content"][0]["text"]
    result = await mission_read.handler({"mission_id": mission["id"]})
    assert not result.get("is_error")
    text = result["content"][0]["text"]
    assert all(value in text for value in ("Observed checks pass", "Preserve the public API", "Reviewer", "Check report"))
    task = mission["tasks"][0]
    tasks.update(task["id"], status="blocked", append_note="Need owner decision")
    refreshed = await mission_read.handler({"mission_id": mission["id"]})
    assert "Need owner decision" in refreshed["content"][0]["text"]
    assert "blocked" in refreshed["content"][0]["text"]


@pytest.mark.asyncio
async def test_mission_read_is_workspace_scoped_and_reports_missing(mission_context, tmp_path):
    from dream.missions import MissionService
    from dream.tools.task_tools import mission_list, mission_read
    workspace, store, _ = mission_context
    foreign = tmp_path / "other-repository"
    foreign.mkdir()
    mission = MissionService(foreign, db_path=store.db_path).mutate("create", {
        "title": "Foreign secret", "goal": "Foreign scope", "acceptance": "Done", "decisions": ""})
    listed = await mission_list.handler({})
    assert "Foreign secret" not in listed["content"][0]["text"]
    for identifier in (mission["id"], "../escape", "", True, 5):
        result = await mission_read.handler({"mission_id": identifier})
        assert result.get("is_error")
        assert "Foreign secret" not in result["content"][0]["text"]
    assert not (workspace / "../escape").exists()


def test_mission_read_tools_are_registered_as_reads():
    from dream.tools.task_tools import TASK_TOOLS
    from dream.core.tool_one_liners import ONE_LINERS
    names = {tool.name for tool in TASK_TOOLS}
    assert {"mission_list", "mission_read"} <= names
    for name in ("mission_list", "mission_read"):
        assert policy.capability(name) == policy.READONLY
        assert name in ONE_LINERS


@pytest.mark.asyncio
async def test_model_task_update_obeys_mission_dependencies(mission_context, monkeypatch):
    from dream.missions import MissionService
    from dream.tools.task_tools import task_update
    workspace, store, tasks = mission_context
    service = MissionService(workspace, db_path=store.db_path)
    mission = service.mutate('create', {'title': 'Dependency check', 'goal': 'Review after build'})
    mission = service.mutate('task_add', {'mission_id': mission['id'], 'expected_revision': mission['revision'],
                                         'title': 'Build'})
    prerequisite = mission['tasks'][0]['id']
    mission = service.mutate('task_add', {'mission_id': mission['id'], 'expected_revision': mission['revision'],
                                         'title': 'Review', 'depends_on': [prerequisite]})
    dependent = mission['tasks'][1]['id']
    blocked = await task_update.handler({'id': dependent, 'status': 'active'})
    assert blocked.get('is_error')
    assert 'prerequisite' in blocked['content'][0]['text']
    assert tasks.get(dependent)['status'] == 'open'
    tasks.update(prerequisite, status='done')
    monkeypatch.setattr(tasks, 'write_threads', lambda: None)
    started = await task_update.handler({'id': dependent, 'status': 'active'})
    assert not started.get('is_error')
    assert service.detail(mission['id'])['tasks'][1]['status'] == 'active'


@pytest.mark.asyncio
async def test_mission_read_pages_without_losing_goal_or_decisions(mission_context):
    import json
    from dream.missions import MissionService
    from dream.tools.task_tools import mission_read
    workspace, store, _ = mission_context
    service = MissionService(workspace, db_path=store.db_path)
    mission = service.mutate('create', {'title': 'Paged work', 'goal': 'Keep the goal', 'decisions': 'Keep decisions'})
    for i in range(7):
        mission = service.mutate('task_add', {'mission_id': mission['id'], 'expected_revision': mission['revision'],
                                             'title': f'Work {i}'})
    first = json.loads((await mission_read.handler({'mission_id': mission['id']}))['content'][0]['text'])
    assert len(first['tasks']) == 5 and first['has_more'] and first['next_offset'] == 5
    second = json.loads((await mission_read.handler({'mission_id': mission['id'], 'offset': 5}))['content'][0]['text'])
    assert len(second['tasks']) == 2 and not second['has_more'] and second['next_offset'] is None
    assert second['goal'] == 'Keep the goal' and second['decisions'] == 'Keep decisions'
    assert {t['id'] for t in first['tasks']} .isdisjoint(t['id'] for t in second['tasks'])
    for fields in ({'offset': True}, {'offset': -1}, {'limit': 0}, {'limit': 11}, {'limit': False}):
        assert (await mission_read.handler({'mission_id': mission['id'], **fields})).get('is_error')


def test_model_admission_serializes_with_a_board_dependency_edit(mission_context, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    import threading
    import dream.missions as missions
    workspace, store, tasks = mission_context
    service = missions.MissionService(workspace, db_path=store.db_path)
    mission = service.mutate('create', {'title': 'Admission race', 'goal': 'Honor prerequisites'})
    for title in ('Prerequisite', 'Dependent'):
        mission = service.mutate('task_add', {'mission_id': mission['id'], 'expected_revision': mission['revision'],
                                             'title': title})
    first, second = [t['id'] for t in mission['tasks']]
    inspected, release, ui_started = threading.Event(), threading.Event(), threading.Event()
    original = missions.dependency_blockers

    def pause_model(conn, task_id):
        result = original(conn, task_id)
        if threading.current_thread().name.startswith('mission-model') and task_id == second:
            inspected.set()
            assert release.wait(5), 'test did not release model admission'
        return result

    def add_dependency():
        ui_started.set()
        return service.mutate('task_update', {'mission_id': mission['id'], 'expected_revision': mission['revision'],
                                              'task_id': second, 'depends_on': [first]})

    monkeypatch.setattr(missions, 'dependency_blockers', pause_model)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='mission-model') as model_pool:
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='mission-ui') as ui_pool:
            started = model_pool.submit(tasks.update, second, status='active')
            try:
                assert inspected.wait(3)
                changed = ui_pool.submit(add_dependency)
                assert ui_started.wait(3)
                with pytest.raises(TimeoutError):
                    changed.result(timeout=.2)
            finally:
                release.set()
            assert started.result(timeout=3)['status'] == 'active'
            with pytest.raises(missions.MissionConflict):
                changed.result(timeout=3)
    final = service.detail(mission['id'])['tasks'][1]
    assert final['status'] == 'active' and final['depends_on'] == []


def test_moved_task_does_not_inherit_another_workspaces_admission_rules(mission_context, tmp_path):
    from dream.missions import MissionService
    workspace, store, tasks = mission_context
    service = MissionService(workspace, db_path=store.db_path)
    mission = service.mutate('create', {'title': 'Original mission', 'goal': 'Scoped dependencies'})
    mission = service.mutate('task_add', {'mission_id': mission['id'], 'expected_revision': mission['revision'],
                                         'title': 'Original prerequisite'})
    first = mission['tasks'][0]['id']
    mission = service.mutate('task_add', {'mission_id': mission['id'], 'expected_revision': mission['revision'],
                                         'title': 'Moving task', 'depends_on': [first]})
    second = mission['tasks'][1]['id']
    tasks.update(second, project=project_key(tmp_path / 'different-workspace'))
    assert tasks.update(second, status='active')['status'] == 'active'
    view = service.detail(mission['id'])
    assert view['tasks'][1]['unavailable'] and view['tasks'][1]['column'] == 'blocked'
