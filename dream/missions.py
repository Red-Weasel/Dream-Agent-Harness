"""Workspace mission planning over the canonical task store; never dispatches work."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import uuid

from . import config
from .memory.project import project_key
from .memory.store import MemoryStore
from .memory.tasks import TaskStore

MAX_TASKS = 100
MAX_MISSIONS = 100
MAX_BRIEF_CHARS = 45000
_SCHEMA = """
CREATE TABLE IF NOT EXISTS lucid_missions (
 id TEXT PRIMARY KEY, project TEXT NOT NULL, title TEXT NOT NULL, goal TEXT NOT NULL,
 acceptance TEXT NOT NULL, decisions TEXT NOT NULL, created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_lucid_missions_project ON lucid_missions(project);
CREATE TABLE IF NOT EXISTS lucid_mission_tasks (
 mission_id TEXT NOT NULL REFERENCES lucid_missions(id), task_id INTEGER NOT NULL UNIQUE,
 owner TEXT NOT NULL DEFAULT '', deliverable TEXT NOT NULL DEFAULT '',
 depends_on TEXT NOT NULL DEFAULT '[]', position INTEGER NOT NULL,
 PRIMARY KEY (mission_id, task_id)
);
CREATE TABLE IF NOT EXISTS lucid_mission_requests (
 project TEXT NOT NULL, request_id TEXT NOT NULL, payload_digest TEXT NOT NULL,
 mission_id TEXT NOT NULL REFERENCES lucid_missions(id),
 PRIMARY KEY (project, request_id)
);
"""


class MissionError(ValueError):
    """Safe user-facing input error."""


class MissionConflict(MissionError):
    """Stale revision or changed session."""


def _text(value, field, limit, required=False):
    if not isinstance(value, str) or len(value) > limit or '\x00' in value:
        raise MissionError(f'{field} must be text of at most {limit} characters.')
    value = value.strip()
    if required and not value:
        raise MissionError(f'{field} is required.')
    return value


def _id(value):
    if type(value) is not int or value < 1:
        raise MissionError('Task ID must be a positive integer.')
    return value


def _mission_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{32}', value):
        raise MissionError('Invalid mission ID.')
    return value


def _completed(task):
    return task and task['status'] == 'done' and (not task['managed_run'] or (
        task['managed_state'] == 'checked_complete' and bool(task['managed_receipt'])))


def dependency_blockers(conn, task_id):
    """Read-only guard usable by TaskStore; missing/moved prerequisite fails closed."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='lucid_mission_tasks'").fetchone():
        return []
    membership = conn.execute(
        'SELECT mt.depends_on,m.project FROM lucid_mission_tasks mt '
        'JOIN lucid_missions m ON m.id=mt.mission_id WHERE mt.task_id=?', (task_id,)).fetchone()
    if not membership:
        return []
    current = conn.execute('SELECT project FROM tasks WHERE id=?', (task_id,)).fetchone()
    if not current or current['project'] != membership['project']:
        # A moved task is unavailable to its former mission. That mission's
        # planning rules must not control work in another workspace.
        return []
    blocked = []
    for dep in json.loads(membership['depends_on']):
        task = conn.execute('SELECT * FROM tasks WHERE id=?', (dep,)).fetchone()
        if not task or task['project'] != membership['project'] or not _completed(task):
            blocked.append(dep)
    return blocked


class _TransactionConnection:
    """Keep TaskStore's validation while its writes join our SQLite transaction."""
    def __init__(self, conn):
        self.conn = conn

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def commit(self):
        pass  # The enclosing mission transaction is the only commit boundary.


class MissionService:
    """Short-lived connections per call. No close/context-manager needed."""
    def __init__(self, workspace, db_path=None):
        self.workspace = str(Path(workspace).expanduser().resolve())
        self.project = project_key(self.workspace)
        self.db_path = db_path if db_path is not None else config.DB_PATH

    @contextmanager
    def _transaction(self, write=False):
        store = MemoryStore(self.db_path)
        try:
            store.project = self.project
            tasks = TaskStore(store)
            store._conn.executescript(_SCHEMA)
            store._conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            tasks._conn = _TransactionConnection(store._conn)
            yield store._conn, tasks
            store._conn.commit()
        except BaseException:
            store._conn.rollback()
            raise
        finally:
            store.close()

    def _detail(self, conn, tasks, mission_id):
        row = conn.execute('SELECT * FROM lucid_missions WHERE id=? AND project=?',
                           (_mission_id(mission_id), self.project)).fetchone()
        if not row:
            raise MissionError('Mission not found in this workspace.')
        mission = dict(row)
        items = []
        for member in conn.execute('SELECT * FROM lucid_mission_tasks WHERE mission_id=? '
                                   'ORDER BY position,task_id', (mission_id,)):
            task = tasks.get(member['task_id'])
            if not task or task['project'] != self.project:
                item = {'id': member['task_id'], 'title': 'Task unavailable in this workspace',
                        'status': 'blocked', 'notes': '', 'column': 'blocked', 'unavailable': True}
            else:
                item = dict(task)
                item['column'] = ('verified' if _completed(task) and task['managed_run'] else
                                  'reported_done' if task['status'] == 'done' else
                                  'review' if task['managed_state'] == 'review_requested' else task['status'])
                item['completion_basis'] = ('checked_record' if item['column'] == 'verified' else
                                             'reported' if item['column'] == 'reported_done' else '')
            item.update(owner=member['owner'], deliverable=member['deliverable'],
                        depends_on=json.loads(member['depends_on']), position=member['position'])
            item['dependency_blockers'] = dependency_blockers(conn, member['task_id'])
            items.append(item)
        mission['tasks'] = items
        mission['counts'] = {c: sum(t['column'] == c for t in items)
                             for c in ('open', 'active', 'blocked', 'review', 'reported_done', 'verified')}
        mission['revision'] = hashlib.sha256(json.dumps(mission, sort_keys=True,
                                             separators=(',', ':')).encode()).hexdigest()
        return mission

    def list(self):
        with self._transaction() as (conn, tasks):
            ids = [r[0] for r in conn.execute('SELECT id FROM lucid_missions WHERE project=? '
                                              'ORDER BY updated_at DESC,id LIMIT ?',
                                              (self.project, MAX_MISSIONS))]
            return [{k: m[k] for k in ('id', 'title', 'goal', 'updated_at', 'revision', 'counts')}
                    for m in (self._detail(conn, tasks, mid) for mid in ids)]

    def detail(self, mission_id):
        with self._transaction() as (conn, tasks):
            return self._detail(conn, tasks, mission_id)

    def _check(self, conn, tasks, payload):
        mission = self._detail(conn, tasks, payload.get('mission_id'))
        if payload.get('expected_revision') != mission['revision']:
            raise MissionConflict('Mission changed. Refresh before applying this edit.')
        return mission

    def _dependencies(self, mission, task_id, value):
        if not isinstance(value, list) or len(value) > MAX_TASKS:
            raise MissionError('Dependencies must be a bounded list of task IDs.')
        deps = [_id(v) for v in value]
        if len(set(deps)) != len(deps) or task_id in deps:
            raise MissionError('Dependencies cannot repeat or include the task itself.')
        graph = {t['id']: t['depends_on'] for t in mission['tasks']}
        available = {t['id'] for t in mission['tasks'] if not t.get('unavailable')}
        if any(d not in available for d in deps):
            raise MissionError('Dependencies must belong to this mission and workspace.')
        graph[task_id] = deps
        visiting, visited = set(), set()

        def walk(node):
            if node in visiting:
                raise MissionError('Task dependencies cannot form a cycle.')
            if node in visited:
                return
            visiting.add(node)
            for dep in graph.get(node, []):
                walk(dep)
            visiting.remove(node)
            visited.add(node)
        for node in graph:
            walk(node)
        return deps

    def mutate(self, action, payload, guard=None):
        fields = {
            'create': {'title', 'goal', 'acceptance', 'decisions', 'request_id'},
            'update': {'title', 'goal', 'acceptance', 'decisions'},
            'task_add': {'title', 'notes', 'owner', 'deliverable', 'depends_on'},
            'task_link': {'task_id'},
            'task_update': {'task_id', 'title', 'notes', 'status', 'owner', 'deliverable', 'depends_on'},
            'task_order': {'task_ids'},
        }
        if action not in fields or not isinstance(payload, dict):
            raise MissionError('Unknown mission operation.')
        identity_fields = set() if action == 'create' else {'mission_id', 'expected_revision'}
        extra = set(payload) - fields[action] - identity_fields
        if extra:
            raise MissionError('Unexpected mission fields.')
        with self._transaction(write=True) as (conn, tasks):
            if guard:
                guard()
            now = datetime.now(timezone.utc).isoformat()
            if action == 'create':
                request_id = payload.get('request_id', str(uuid.uuid4()))
                if (not isinstance(request_id, str) or not re.fullmatch(
                        r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', request_id)):
                    raise MissionError('request_id must be a canonical UUID string.')
                values = [_text(payload.get(k, ''), k, n, required=k in ('title', 'goal'))
                          for k, n in (('title', 200), ('goal', 8000), ('acceptance', 8000), ('decisions', 8000))]
                digest = hashlib.sha256(json.dumps(values, separators=(',', ':')).encode()).hexdigest()
                previous = conn.execute('SELECT payload_digest,mission_id FROM lucid_mission_requests '
                                        'WHERE project=? AND request_id=?', (self.project, request_id)).fetchone()
                if previous:
                    if previous['payload_digest'] != digest:
                        raise MissionConflict('Creation request changed. Refresh before starting a new mission.')
                    result = self._detail(conn, tasks, previous['mission_id'])
                    if guard:
                        guard()
                    return result
                if conn.execute('SELECT count(*) FROM lucid_missions WHERE project=?',
                                (self.project,)).fetchone()[0] >= MAX_MISSIONS:
                    raise MissionError('This workspace has reached its saved mission limit.')
                mission_id = uuid.uuid4().hex
                conn.execute('INSERT INTO lucid_missions '
                             '(id,project,title,goal,acceptance,decisions,created_at,updated_at) '
                             'VALUES (?,?,?,?,?,?,?,?)', (mission_id, self.project, *values, now, now))
                conn.execute('INSERT INTO lucid_mission_requests VALUES (?,?,?,?)',
                             (self.project, request_id, digest, mission_id))
            else:
                mission = self._check(conn, tasks, payload)
                mission_id = mission['id']
                if action == 'update':
                    for key, limit in (('title', 200), ('goal', 8000), ('acceptance', 8000), ('decisions', 8000)):
                        if key in payload:
                            value = _text(payload[key], key, limit, key in ('title', 'goal'))
                            conn.execute(f'UPDATE lucid_missions SET {key}=? WHERE id=?', (value, mission_id))
                elif action in ('task_add', 'task_link'):
                    if len(mission['tasks']) >= MAX_TASKS:
                        raise MissionError('This mission has reached its task limit.')
                    if action == 'task_add':
                        title = _text(payload.get('title'), 'title', 200, True)
                        notes = _text(payload.get('notes', ''), 'notes', 4000)
                        task = tasks.add(title, notes, project=self.project)
                    else:
                        task = tasks.get(_id(payload.get('task_id')))
                        if not task or task['project'] != self.project:
                            raise MissionError('Task not found in this workspace.')
                        if conn.execute('SELECT 1 FROM lucid_mission_tasks WHERE task_id=?', (task['id'],)).fetchone():
                            raise MissionError('Task already belongs to a mission.')
                    owner = _text(payload.get('owner', ''), 'owner', 200)
                    deliverable = _text(payload.get('deliverable', ''), 'deliverable', 2000)
                    deps = self._dependencies(mission, task['id'], payload.get('depends_on', []))
                    conn.execute('INSERT INTO lucid_mission_tasks VALUES (?,?,?,?,?,?)',
                                 (mission_id, task['id'], owner, deliverable, json.dumps(deps), len(mission['tasks'])))
                elif action == 'task_update':
                    task_id = _id(payload.get('task_id'))
                    member = next((t for t in mission['tasks'] if t['id'] == task_id), None)
                    if not member or member.get('unavailable'):
                        raise MissionError('Task not found in this mission and workspace.')
                    for key, limit in (('owner', 200), ('deliverable', 2000)):
                        if key in payload:
                            value = _text(payload[key], key, limit)
                            conn.execute(f'UPDATE lucid_mission_tasks SET {key}=? WHERE task_id=?', (value, task_id))
                    if 'depends_on' in payload:
                        deps = self._dependencies(mission, task_id, payload['depends_on'])
                        conn.execute('UPDATE lucid_mission_tasks SET depends_on=? WHERE task_id=?',
                                     (json.dumps(deps), task_id))
                    values = {}
                    for key, limit in (('title', 200), ('notes', 4000)):
                        if key in payload:
                            values[key] = _text(payload[key], key, limit, key == 'title')
                    if 'status' in payload:
                        if payload['status'] not in ('open', 'active', 'blocked', 'done'):
                            raise MissionError('Unsupported task status.')
                        values['status'] = payload['status']
                    next_status = values.get('status', member['status'])
                    if next_status == 'active' and dependency_blockers(conn, task_id):
                        raise MissionError('Complete this task’s dependencies before starting it.')
                    try:
                        tasks.update(task_id, **values)
                    except ValueError as exc:
                        raise MissionError(str(exc)) from exc
                elif action == 'task_order':
                    order = payload.get('task_ids')
                    if not isinstance(order, list) or len(order) != len(mission['tasks']):
                        raise MissionError('Order must contain every mission task exactly once.')
                    order = [_id(v) for v in order]
                    if len(set(order)) != len(order) or set(order) != {t['id'] for t in mission['tasks']}:
                        raise MissionError('Order must contain every mission task exactly once.')
                    for pos, task_id in enumerate(order):
                        conn.execute('UPDATE lucid_mission_tasks SET position=? WHERE task_id=?', (pos, task_id))
                conn.execute('UPDATE lucid_missions SET updated_at=?,version=version+1 WHERE id=?', (now, mission_id))
            result = self._detail(conn, tasks, mission_id)
            if guard:
                guard()
            return result

    def handoff(self, mission_id, expected_revision):
        with self._transaction() as (conn, tasks):
            mission = self._check(conn, tasks, {'mission_id': mission_id, 'expected_revision': expected_revision})
            lines = [f"Continue mission: {mission['title']}", f"Mission ID: {mission_id}",
                     f"Goal: {mission['goal']}", f"Acceptance criteria: {mission['acceptance'] or 'Not specified'}",
                     f"Accepted decisions: {mission['decisions'] or 'None recorded'}", '',
                     'Planning owners are labels, not running-agent assignments. Reported done is unverified.',
                     'Inspect outputs and dependencies before continuing. Use these task IDs with task tools.', '']
            header = list(lines)
            for task in mission['tasks']:
                lines.append(f"Task #{task['id']}: {task['title']} [{task['column']}]")
                lines.append(f"Planning owner: {task['owner'] or 'Unassigned'}; dependencies: {task['depends_on']}")
                lines.append(f"Deliverable: {task['deliverable'] or 'Not specified'}")
                if task['notes']:
                    lines.append(f"Notes: {task['notes']}")
            text = '\n'.join(lines)
            compact = len(text) > MAX_BRIEF_CHARS
            if compact:
                lines = header + [
                    'Compact continuation: task notes, deliverables, planning owners and dependencies are omitted here.',
                    'Task titles are shortened to 80 characters. Full goal, acceptance criteria and decisions are retained.',
                    f'Use mission_read(mission_id="{mission_id}", offset=0, limit=10), then page with offset',
                    'and limit until every task has been read. Inspect full notes, owners and dependencies before acting.', '']
                for task in mission['tasks']:
                    title = task['title'][:80] + ('…' if len(task['title']) > 80 else '')
                    lines.append(f"Task #{task['id']}: {title} [{task['column']}]")
                text = '\n'.join(lines)
            return {'mission_id': mission_id, 'revision': mission['revision'], 'text': text, 'compact': compact}
