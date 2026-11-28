"""Private durable mission-run orchestration, separate from interactive Chat.

Launches are recorded before process creation. An uncertain launch or a lost
owner is never automatically replayed. Worker frames are a transport for managed
runner facts, not completion authority supplied by browser clients.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, ExitStack
import inspect
import fcntl
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import stat
import time
import uuid

from .core.phase_plan import _predicate
from .memory.project import project_key
from .missions import MissionConflict, MissionError, MissionService
from . import mission_workspaces as copies

ACTIVE = {'preparing', 'integrating', 'starting', 'running', 'pausing', 'paused', 'stopping', 'needs_attention'}
TERMINAL = {'accepted', 'failed', 'stopped', 'integrated', 'launch_failed', 'unfinished'}
MAX_FRAME = 65536


async def _io(function, *args, **kwargs):
    """Keep filesystem work off Chat's loop; finish admitted IO before returning.

    Cancellation cannot detach a mutating integration from its journal/registry
    commit. The caller still performs its identity guard before launching work.
    """
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                return task.result()


def _string(value, name, maximum=512):
    if not isinstance(value, str) or not value.strip() or len(value.encode('utf-8')) > maximum or '\x00' in value:
        raise MissionError('Invalid ' + name + '.')
    return value.strip()


def _json_file(path, value):
    from .core.run_state import atomic_write
    atomic_write(path, json.dumps(value, allow_nan=False))
    path.chmod(0o600)


@contextmanager
def _worker_lease(root, run):
    path = root / run['run_id'] / 'state' / '.worker.lock'
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise MissionError('Worker ownership marker is not a regular file.')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise MissionConflict('The original worker still owns this run. Recovery was not started.') from exc
        yield
    finally:
        os.close(fd)


@contextmanager
def _recovery_admission_lease(root, run):
    """Serialize read-side journal inspection with new process admission across hosts."""
    with copies.directory(root / run['run_id'] / 'state') as directory:
        fd = os.open('.recovery-admission.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise MissionError('Unsafe recovery admission fence.')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise MissionConflict('Recovery inspection or admission is in progress; retry shortly.') from exc
        yield
    finally:
        os.close(fd)


async def _hold_recovery_admission(stack, root, run):
    deadline = time.monotonic() + 2
    while True:
        try:
            stack.enter_context(_recovery_admission_lease(root, run))
            return
        except MissionConflict:
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(.01)


def _admission(root, run, admitted):
    state = root / run['run_id'] / 'state'
    if state.is_dir():
        _json_file(state / 'admission.json', {'attempt_id': run.get('attempt_id'), 'admitted': admitted})


def _process_ticks(pid):
    if type(pid) is not int or pid < 1:
        return None
    try:
        value = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8')
        return value[value.rfind(')') + 2:].split()[19]
    except (OSError, IndexError):
        return None


def _runtime_state(run, root):
    pid, ticks = run.get('pid'), run.get('proc_start_ticks')
    if not pid or not ticks:
        try:
            marker = json.loads((root / run['run_id'] / 'state' / 'worker-owner.json').read_text(encoding='utf-8'))
            pid, ticks = marker.get('pid'), marker.get('proc_start_ticks')
        except (OSError, ValueError):
            return 'unknown'
    if type(pid) is not int or not isinstance(ticks, (str, int)):
        return 'unknown'
    current = _process_ticks(pid)
    if current is None:
        return 'dead' if not Path(f'/proc/{pid}').exists() else 'unknown'
    return 'alive' if current == str(ticks) else 'dead'


def _recovery(run, root):
    if run['options'].get('strategy') == 'swarm':
        recovery = dict(run.get('recovery') or {})
        try:
            from .mission_swarm_store import SwarmStore, bounded_recovery
            recovery = SwarmStore(root / run['run_id'] / 'state', create=False, readonly=True).recovery()
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            recovery = bounded_recovery(recovery)
            recovery.update(inspection_unavailable=True, available=False, reason='Saved swarm journals are unavailable; inspect retained files or leave this run unfinished. Nothing was replayed.')
        children = recovery.get('children', [])
        by_token = {child.get('claim_token'): child for child in children if isinstance(child, dict)}
        def entries(key):
            raw = recovery.get(key, {})
            if not isinstance(raw, dict):
                return []
            rows = []
            for identity, saved in raw.items():
                token = identity.partition(':')[0]
                child = by_token.get(token, {})
                rows.append({**(saved if isinstance(saved, dict) else {}), 'id': identity,
                             'claim_token': token, 'actor_id': child.get('actor_id'),
                             'task_id': child.get('task_id')})
            return rows
        recovery.update(available=recovery.get('available', False),
                        schedule_id=recovery.get('schedule_id') or run.get('schedule_id'),
                        actions=entries('unresolved_actions'), checks=entries('unfinished_checks'))
        recovery.setdefault('children', [])
        return recovery
    from .core.run_state import inspect_run
    result = {'available': False, 'actions': [], 'checks': [], 'schedule_id': run.get('schedule_id')}
    if not run.get('schedule_id'):
        result['reason'] = 'No managed schedule was recorded before interruption.'
        return result
    try:
        base = root / run['run_id'] / 'state' / 'schedules'
        observed = inspect_run(base, run['schedule_id'])
        schedule = observed['state']['phase_schedule']
        result.update(available=True, ownership=observed['ownership'], cursor=schedule['cursor'],
                      dispatches=schedule['dispatches'], limits=run['options']['limits'])
        if schedule['cursor'] < len(schedule['phases']):
            phase = schedule['phases'][schedule['cursor']]
            if phase.get('run_id'):
                child = inspect_run(base / 'children', phase['run_id'])['state']
                result['actions'] = list((child.get('managed') or {}).get('unresolved', {}).values())
                check = child.get('phase_check') or {}
                if check.get('status') == 'started':
                    result['checks'] = [{k: v for k, v in check.items() if k in {'id', 'status', 'check_name', 'check_version'}}]
        return result
    except (OSError, ValueError, KeyError, TypeError):
        result['reason'] = 'Saved recovery evidence is unavailable; no action IDs were inferred.'
        return result


def _sequence_coordination(run, root):
    from .core.run_state import inspect_run
    if not run.get('schedule_id'):
        return {'assignments': [], 'captains': [], 'active_workers': 0, 'available': False}
    try:
        schedule = inspect_run(root / run['run_id'] / 'state' / 'schedules', run['schedule_id'])['state']['phase_schedule']
        tasks = {f"task-{t['task_id']}": t for t in run['plan']['tasks']}
        assignments = []
        for phase in schedule['phases']:
            task = tasks.get(phase['id'])
            if task is None:
                continue
            completion = phase.get('completion') or {}
            assignments.append({'task_id': task['task_id'], 'status': phase['status'],
                                'provider': run['options']['provider'], 'model': run['options']['model'],
                                'worker_id': phase.get('run_id'), 'attempt': 1 if phase.get('run_id') else 0,
                                'claim_id': phase.get('run_id'), 'allowed_path_count': len(task['allowed_paths']),
                                'blocked_by': task['depends_on'] if phase['status'] == 'pending' else [],
                                'receipt_id': completion.get('receipt_id'), 'checked': bool(completion.get('receipt_id'))})
        return {'assignments': assignments, 'captains': [], 'available': True,
                'active_workers': int(run['status'] in {'running', 'pausing'}),
                'dispatches': schedule['dispatches'], 'max_dispatches': run['options']['limits']['max_dispatches'],
                'deadline': schedule['deadline']}
    except (OSError, ValueError, KeyError, TypeError):
        return {'assignments': [], 'captains': [], 'active_workers': 0, 'available': False}


def _verified(run, root):
    if run['options'].get('strategy') == 'swarm':
        from .mission_swarm_store import verify_swarm_completion_evidence
        return verify_swarm_completion_evidence(root / run['run_id'] / 'state', run.get('receipts'))
    from .mission_execution import verify_completion_evidence
    return bool(run.get('schedule_id') and isinstance(run.get('receipts'), dict) and
                verify_completion_evidence(root / run['run_id'] / 'state',
                                           run['schedule_id'], run['receipts']))


def _request(payload):
    value = _string(payload.get('request_id'), 'request ID', 128)
    if not re.fullmatch(r'[A-Za-z0-9_.:-]+', value):
        raise MissionError('Invalid request ID.')
    return value


def _bounded(value, name, lo, hi):
    if type(value) is not int or not lo <= value <= hi:
        raise MissionError(f'{name} must be between {lo} and {hi}.')
    return value


class JsonWorker:
    def __init__(self, process, run_id=None, shutdown_grace=8):
        self.run_id = run_id
        self.shutdown_grace = shutdown_grace
        self._send_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self.process = process
        self.pid = process.pid
        self.sequence = 0

    @classmethod
    async def start(cls, manifest):
        trusted = str(Path(__file__).resolve().parent.parent)
        document = json.loads(Path(manifest).read_text(encoding='utf-8'))
        module = 'dream.mission_worker'
        bootstrap = 'import sys,runpy; sys.path.insert(0, ' + repr(trusted) + '); runpy.run_module(' + repr(module) + ', run_name="__main__")'
        env = {k: v for k, v in os.environ.items() if not k.startswith(('PYTHON', 'LD_', 'DYLD_'))}
        process = await asyncio.create_subprocess_exec(
            sys.executable, '-I', '-c', bootstrap, '--manifest', str(Path(manifest).resolve()),
            cwd=str(Path(manifest).resolve().parent), env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=MAX_FRAME + 1)
        return cls(process, document.get('run_id'), 30 if document.get('options', {}).get('strategy') == 'swarm' else 8)

    async def events(self):
        while line := await self.process.stdout.readline():
            if len(line) > MAX_FRAME:
                raise MissionError('Worker event exceeds its size limit.')
            frame = json.loads(line)
            if self.run_id is None and isinstance(frame, dict):
                self.run_id = frame.get('run_id')
            yield frame
        await self.process.wait()

    async def send(self, action, data, run_id):
        async with self._send_lock:
            self.sequence += 1
            self.run_id = self.run_id or run_id
            if run_id != self.run_id:
                raise MissionError('Command targets a different worker process.')
            frame = {'kind': 'command', 'run_id': run_id, 'seq': self.sequence,
                     'data': {**data, 'action': action}}
            body = (json.dumps(frame, allow_nan=False) + '\n').encode()
            if len(body) > MAX_FRAME:
                raise MissionError('Worker command exceeds its size limit.')
            self.process.stdin.write(body)
            await self.process.stdin.drain()

    async def close(self):
        async with self._close_lock:
            if self.process.returncode is not None:
                return
            try:
                if self.run_id:
                    await asyncio.wait_for(self.send('stop', {'request_id': 'shutdown-' + uuid.uuid4().hex}, self.run_id), 2)
            except (BrokenPipeError, ConnectionError, OSError, TimeoutError):
                pass
            if self.process.stdin is not None:
                self.process.stdin.close()
                try:
                    await asyncio.wait_for(self.process.stdin.wait_closed(), 1)
                except (BrokenPipeError, ConnectionError, OSError, TimeoutError):
                    pass
            try:
                await asyncio.wait_for(self.process.wait(), self.shutdown_grace)
                return
            except TimeoutError:
                pass
            if self.process.returncode is None:
                self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 3)
            except TimeoutError:
                if self.process.returncode is None:
                    self.process.kill()
                await self.process.wait()


class MissionRunService:
    def __init__(self, root=None, worker_factory=None):
        self.root = Path(root) if root is not None else Path(os.environ.get('XDG_STATE_HOME', str(Path.home() / '.local' / 'state'))) / 'dream' / 'mission-runs'
        self.root = Path(os.path.abspath(self.root))
        fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in self.root.parts[1:]:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
        finally:
            os.close(fd)
        with copies.directory(self.root) as fd:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid():
                raise MissionError('Run storage must belong to this user.')
            os.fchmod(fd, 0o700)
            self.root_fd = os.dup(fd)
        handle = os.open('registry.sqlite3', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=self.root_fd)
        try:
            info = os.fstat(handle)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                raise MissionError('Unsafe run registry storage.')
            os.fchmod(handle, 0o600)
        finally:
            os.close(handle)
        self.db = Path(f'/proc/self/fd/{self.root_fd}/registry.sqlite3')
        self.owner = uuid.uuid4().hex
        self.worker_factory = worker_factory or JsonWorker.start
        self.workers = {}
        self.readers = {}
        self.lock = asyncio.Lock()
        self.closed = False
        with self._transaction() as conn:
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS previews(id TEXT PRIMARY KEY, origin TEXT NOT NULL, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, origin TEXT NOT NULL, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS requests(origin TEXT NOT NULL, id TEXT NOT NULL, digest TEXT NOT NULL,
                    result TEXT NOT NULL, PRIMARY KEY(origin,id));
            ''')

    @contextmanager
    def _transaction(self):
        conn = sqlite3.connect(self.db, timeout=0.05)
        try:
            conn.execute('PRAGMA synchronous=FULL')
            conn.execute('BEGIN IMMEDIATE')
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _save(self, conn, run):
        run['updated_at'] = time.time()
        conn.execute('INSERT OR REPLACE INTO runs VALUES(?,?,?)',
                     (run['run_id'], run['origin_workspace'], json.dumps(run, allow_nan=False)))

    def _load(self, conn, run_id, origin, *, reconcile=True):
        row = conn.execute('SELECT body FROM runs WHERE id=? AND origin=?', (run_id, origin)).fetchone()
        if not row:
            raise MissionError('Run not found in this workspace.')
        run = json.loads(row[0])
        host_alive = _process_ticks(run.get('host_pid')) == run.get('host_start_ticks') and bool(run.get('host_start_ticks'))
        if reconcile and run['status'] in ACTIVE and run['owner'] != self.owner and not host_alive and _runtime_state(run, self.root) != 'alive':
            # A second host must neither attach to an unowned PID nor replay it.
            run['status'] = 'needs_attention'
            run['reason'] = 'Run process is not owned by this host. No work was replayed.'
            self._save(conn, run)
        return run

    def _result(self, run):
        visible = dict(run)
        visible.pop('baseline', None)
        visible.pop('owner', None)
        visible['capabilities'] = {
            'pause': run['status'] == 'running' and run['run_id'] in self.workers,
            'stop': run['status'] in ACTIVE and run['run_id'] in self.workers,
            'resume': (run['status'] == 'paused' and run['run_id'] in self.workers) or
                      (run['status'] in {'needs_attention', 'stopped'} and bool(run.get('schedule_id')) and run['run_id'] not in self.workers),
            'review': True,
            'abandon': run['status'] in ACTIVE - {'preparing', 'integrating'} and run['run_id'] not in self.workers,
            'integrate': run['status'] == 'accepted' and bool(run.get('receipts')),
        }
        return {'run_id': run['run_id'], 'status': run['status'], 'run': visible}

    async def _observe_recovery(self, run, origin):
        def pending(reason):
            return {'available': False, 'actions': [], 'checks': [], 'children': [],
                    'schedule_id': run.get('schedule_id'), 'reason': reason}
        coordination = run.get('coordination', {'assignments': [], 'captains': [], 'active_workers': 0, 'available': False})
        inspectable = {'needs_attention', 'stopped', 'accepted', 'integrated', 'failed', 'unfinished'}
        if run['run_id'] in self.workers or _runtime_state(run, self.root) == 'alive':
            return run, pending('This worker is still live. Stop it before reviewing interrupted recovery; no active journals were inspected.'), coordination
        if run['status'] not in inspectable:
            return run, pending('Worker admission is pending; recovery journals are not inspected during startup.'), coordination
        if _runtime_state(run, self.root) != 'dead':
            return run, pending('Worker ownership is unknown; no journals were inspected. Review the original instance or leave the run unfinished.'), coordination
        try:
            with _recovery_admission_lease(self.root, run):
                # Recheck after fencing: another host may have admitted a replacement
                # between the initial status snapshot and this observation.
                with self._transaction() as conn:
                    current = self._load(conn, run['run_id'], origin)
                run = current
                if run['status'] not in inspectable or run['run_id'] in self.workers or _runtime_state(run, self.root) != 'dead':
                    return run, pending('Worker admission changed or ownership is live/unknown; no journals were inspected.'), coordination
                recovery = await _io(_recovery, run, self.root)
                if run['options'].get('strategy', 'sequence') == 'sequence':
                    coordination = await _io(_sequence_coordination, run, self.root)
                return run, recovery, coordination
        except MissionConflict:
            return run, pending('Recovery inspection or admission is in progress; retry shortly.'), coordination

    def _mission(self, origin, payload):
        mission = MissionService(origin).detail(payload.get('mission_id'))
        if payload.get('expected_revision') != mission['revision']:
            raise MissionConflict('Mission changed. Refresh before changing execution.')
        return mission

    def _plan(self, mission, payload):
        raw = payload.get('options', {})
        if not isinstance(raw, dict):
            raise MissionError('Expected launch options.')
        if set(raw) - {'provider', 'model', 'profile', 'effort', 'mode', 'max_dispatches', 'max_wall_seconds', 'concurrency', 'limits', 'strategy', 'per_provider_limit', 'captains'}:
            raise MissionError('Unknown launch option.')
        strategy = raw.get('strategy', 'sequence')
        if strategy not in {'sequence', 'swarm'}:
            raise MissionError('Strategy must be sequence or swarm.')
        provider = _string(raw.get('provider'), 'provider')
        provider = {'claude': 'anthropic', 'chatgpt': 'codex'}.get(provider, provider)
        if provider not in {'anthropic', 'codex', 'gemini', 'grok', 'antigravity', 'copilot'}:
            raise MissionError('Select a configured frontier provider.')
        limits = raw.get('limits', {})
        if not isinstance(limits, dict) or set(limits) - {'max_dispatches', 'max_wall_seconds'}:
            raise MissionError('Invalid limits.')
        options = {'provider': provider, 'model': _string(raw.get('model'), 'model', 256),
                   'profile': _string(raw.get('profile', 'balanced'), 'profile'),
                   'effort': (None if raw.get('effort') in (None, '') else _string(raw['effort'], 'effort')),
                   'mode': _string(raw.get('mode', 'accept-edits'), 'mode'),
                   'concurrency': _bounded(raw.get('concurrency', 2 if strategy == 'swarm' else 1), 'Concurrency', 1, 32 if strategy == 'swarm' else 1),
                   'limits': {'max_dispatches': _bounded(raw.get('max_dispatches', limits.get('max_dispatches', 64)), 'Dispatch limit', 1, 512),
                              'max_wall_seconds': _bounded(raw.get('max_wall_seconds', limits.get('max_wall_seconds', 3600)), 'Wall time', 1, 86400)}}
        if options['profile'] not in {'lean', 'balanced', 'frontier'}:
            raise MissionError('Profile must be lean, balanced or frontier.')
        if options['effort'] not in {None, 'none', 'off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'}:
            raise MissionError('Invalid reasoning effort.')
        if options['mode'] not in {'ask', 'accept-edits', 'auto'}:
            raise MissionError('Mode must be ask, accept-edits or auto.')
        from .core.profiles import resolve_profile
        from .core.providers import get_provider
        try:
            options['runtime_profile'] = asdict(resolve_profile(get_provider(provider), options['profile'], model=options['model']))
        except (ValueError, KeyError) as exc:
            raise MissionError('Selected runtime profile is invalid; review agent settings.') from exc
        items = payload.get('tasks')
        maximum = 100 if strategy == 'swarm' else 32
        if not isinstance(items, list) or not 1 <= len(items) <= maximum:
            raise MissionError(f'Select between 1 and {maximum} tasks with acceptance checks.')
        members = {t['id']: t for t in mission['tasks']}
        tasks, ids = [], set()
        for item in items:
            if not isinstance(item, dict) or set(item) - {'task_id', 'acceptance', 'commands', 'allowed_paths', 'worker'}:
                raise MissionError('Unknown task execution fields.')
            tid = item.get('task_id')
            if type(tid) is not int or tid not in members or tid in ids:
                raise MissionError('Task IDs must be distinct members of this mission.')
            ids.add(tid)
            member = members[tid]
            predicates = item.get('acceptance', [])
            if not isinstance(predicates, list) or not 1 <= len(predicates) <= 16:
                raise MissionError('Each task needs 1–16 file acceptance predicates.')
            try:
                for p in predicates:
                    _predicate(p)
                    copies.relative(p['path'])
            except (ValueError, TypeError, KeyError) as exc:
                raise MissionError('Invalid file acceptance predicate.') from exc
            paths = item.get('allowed_paths', [])
            if not isinstance(paths, list) or not 1 <= len(paths) <= 64:
                raise MissionError('Each task needs explicit allowed paths.')
            for path in paths:
                copies.relative(path)
            commands = item.get('commands', [])
            if not isinstance(commands, list) or len(commands) > 8:
                raise MissionError('At most eight test commands per task.')
            for command in commands:
                if not isinstance(command, dict) or set(command) != {'argv', 'timeout'}:
                    raise MissionError('A command requires argv and timeout.')
                argv = command['argv']
                if not isinstance(argv, list) or not 1 <= len(argv) <= 64:
                    raise MissionError('Command argv must be a bounded list.')
                for arg in argv:
                    _string(arg, 'command argument', 2048)
                _bounded(command['timeout'], 'Command timeout', 1, 300)
            tasks.append({'task_id': tid, 'title': member['title'], 'goal': member.get('notes') or member['title'],
                          'contract': member.get('deliverable') or member['title'], 'owner': member.get('owner', ''),
                          'depends_on': member['depends_on'], 'allowed_paths': paths,
                          'acceptance': predicates, 'commands': commands})
            if strategy == 'swarm':
                tasks[-1]['worker'] = self._worker_selection(item.get('worker', {}), options)
            elif item.get('worker'):
                raise MissionError('Per-task worker selections require swarm strategy.')
        for task in tasks:
            omitted = [d for d in task['depends_on'] if d not in ids]
            if omitted:
                raise MissionError(f"Include prerequisite task IDs {', '.join(map(str, omitted))} to recheck their current outputs; historical task labels are not current byte proofs.")
        ordered, remaining = [], list(tasks)
        while remaining:
            ready = [t for t in remaining if all(d in {x['task_id'] for x in ordered} for d in t['depends_on'])]
            if not ready:
                raise MissionError('Include all dependencies; dependency graph must be acyclic.')
            for task in ready:
                ordered.append(task)
                remaining.remove(task)
        plan = {'goal': mission['goal'], 'acceptance': mission['acceptance'], 'decisions': mission['decisions'], 'tasks': ordered}
        if strategy == 'swarm':
            options['strategy'] = 'swarm'
            options['per_provider_limit'] = _bounded(raw.get('per_provider_limit', options['concurrency']), 'Provider concurrency', 1, 32)
            captains = raw.get('captains', [])
            if not isinstance(captains, list) or len(captains) > 4:
                raise MissionError('Select at most four captains.')
            normalized, assigned, names = [], set(), set()
            for captain in captains:
                if not isinstance(captain, dict) or set(captain) - {'id', 'task_ids', 'provider', 'model', 'profile', 'effort'}:
                    raise MissionError('Captain fields are invalid; nested teams are not supported.')
                name = _string(captain.get('id'), 'captain ID', 48)
                if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]*', name) or name in names:
                    raise MissionError('Captain IDs must be distinct safe names.')
                group = captain.get('task_ids')
                if not isinstance(group, list) or not group or any(type(tid) is not int for tid in group) or len(set(group)) != len(group) or set(group) - ids or set(group) & assigned:
                    raise MissionError('Each task may belong to only one selected captain team.')
                if not captain.get('provider') or not captain.get('model'):
                    raise MissionError('Each captain needs an explicit provider and model.')
                worker = self._worker_selection({k: captain[k] for k in ('provider', 'model', 'profile', 'effort') if k in captain}, options)
                normalized.append({'id': name, 'task_ids': group, **worker})
                assigned.update(group)
                names.add(name)
            options['captains'] = normalized
            minimum = 4 * len(tasks) + 2 * len(captains)
            if options['limits']['max_dispatches'] < minimum:
                raise MissionError(f'This swarm needs at least {minimum} global dispatches for workers, independent reviews, captains and final checks.')
        elif raw.get('captains') or raw.get('per_provider_limit') not in (None, 1):
            raise MissionError('Captains and provider concurrency require swarm strategy.')
        return plan, options

    def _worker_selection(self, raw, inherited):
        if not isinstance(raw, dict) or set(raw) - {'provider', 'model', 'profile', 'effort'}:
            raise MissionError('Worker overrides may only select provider, model, profile and effort.')
        choice = {key: raw.get(key) or inherited[key] for key in ('provider', 'model', 'profile', 'effort')}
        # An explicit provider default is different from an omitted override.
        if 'effort' in raw:
            choice['effort'] = None if raw['effort'] in (None, '') else raw['effort']
        choice['provider'] = {'claude': 'anthropic', 'chatgpt': 'codex'}.get(choice['provider'], choice['provider'])
        if choice['provider'] not in {'anthropic', 'codex', 'gemini', 'grok', 'antigravity', 'copilot'}:
            raise MissionError('Select a configured frontier worker provider.')
        _string(choice['model'], 'worker model', 256)
        if choice['profile'] not in {'lean', 'balanced', 'frontier'} or choice['effort'] not in {None, 'none', 'off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'}:
            raise MissionError('Worker profile or effort is invalid.')
        from .core.profiles import resolve_profile
        from .core.providers import get_provider
        choice['runtime_profile'] = asdict(resolve_profile(get_provider(choice['provider']), choice['profile'], model=choice['model']))
        return choice

    async def dispatch(self, action, payload, *, workspace, session_id, guard=None):
        if self.closed:
            raise MissionError('Mission execution host is closed.')
        action = action.removeprefix('run_')
        if not isinstance(payload, dict):
            raise MissionError('Expected an object payload.')
        fields = {'mission_id', 'expected_revision', 'request_id', 'run_id'}
        fields |= {
            'preview': {'options', 'tasks'},
            'start': {'preview_id', 'plan_sha256', 'options', 'tasks'},
            'resume': {'note', 'reconciled_actions', 'reconciled_checks', 'options', 'tasks'},
            'pause': {'options', 'tasks'}, 'stop': {'options', 'tasks'},
            'abandon': {'note', 'acknowledge_runtime_uncertainty'},
            'permission': {'permission_id', 'decision', 'options', 'tasks'},
            'integrate': {'review_sha256', 'options', 'tasks'},
        }.get(action, set())
        if set(payload) - fields:
            raise MissionError('Unknown mission run request fields.')
        origin = str(Path(workspace).resolve(strict=True))
        relaunch = False
        if self.root.resolve().is_relative_to(Path(origin)):
            parts = self.root.resolve().relative_to(Path(origin)).parts
            if not parts or not copies.excluded(parts[0]):
                raise MissionError('Run storage must be outside copied project inputs.')
        if guard:
            guard()
        if action == 'list':
            with self._transaction() as conn:
                rows = conn.execute('SELECT id FROM runs WHERE origin=? ORDER BY rowid DESC LIMIT 100', (origin,)).fetchall()
                runs = [self._result(self._load(conn, row[0], origin))['run'] for row in rows]
            return {'runs': runs}
        if action in {'status', 'review'}:
            with self._transaction() as conn:
                run = self._load(conn, payload.get('run_id'), origin)
            run, recovery, coordination = await self._observe_recovery(run, origin)
            if run['options'].get('strategy') == 'swarm' and recovery.get('schedule_id') == run['run_id'] and not run.get('schedule_id'):
                # Observed durable swarm identity, even if the host missed ready/checkpoint.
                with self._transaction() as conn:
                    current = self._load(conn, run['run_id'], origin)
                    if current.get('attempt_id') == run.get('attempt_id'):
                        current['schedule_id'] = run['run_id']
                        self._save(conn, current)
                        run = current
            result = self._result(run)
            result['run']['recovery'] = recovery
            if run['run_id'] not in self.workers:
                result['run']['capabilities']['resume'] = result['run']['capabilities']['resume'] and recovery.get('available', False)
            if run['options'].get('strategy', 'sequence') == 'sequence':
                result['run']['coordination'] = coordination
            if action == 'review':
                if not run.get('baseline'):
                    raise MissionConflict('Snapshot is still being prepared.')
                result['review'] = await _io(copies.review, run['execution_workspace'], run['baseline'])
            return result
        async with self.lock:
            with ExitStack() as admission_fences:
                if action == 'preview':
                    mission = self._mission(origin, payload)
                    plan, options = self._plan(mission, payload)
                    source = await _io(copies.scan, origin)
                    preview = {'preview_id': uuid.uuid4().hex, 'mission_id': mission['id'],
                               'expected_revision': mission['revision'], 'origin_workspace': origin,
                               'plan': plan, 'tasks': plan['tasks'], 'options': options, 'source': source,
                               'created_at': time.time()}
                    if options.get('strategy') == 'swarm':
                        preview['minimum_dispatches'] = 4 * len(plan['tasks']) + 2 * len(options['captains'])
                    preview['plan_sha256'] = copies.digest(preview)
                    if guard:
                        guard()
                    with self._transaction() as conn:
                        conn.execute('INSERT INTO previews VALUES(?,?,?)', (preview['preview_id'], origin, json.dumps(preview)))
                    return preview
                if action not in {'start', 'pause', 'stop', 'resume', 'permission', 'integrate', 'abandon'}:
                    raise MissionError('Unknown mission run operation.')
                request = _request(payload)
                fingerprint = copies.digest({'action': action, 'payload': payload})
                resume_recovery = None
                if action == 'resume':
                    with self._transaction() as conn:
                        old = conn.execute('SELECT digest,result FROM requests WHERE origin=? AND id=?', (origin, request)).fetchone()
                        if old:
                            if old[0] != fingerprint:
                                raise MissionConflict('Request ID was reused for different work.')
                            return json.loads(old[1])
                        inspected = self._load(conn, payload.get('run_id'), origin)
                    if inspected['run_id'] not in self.workers:
                        await _hold_recovery_admission(admission_fences, self.root, inspected)
                        with self._transaction() as conn:
                            # Another host may have committed this request while we waited.
                            old = conn.execute('SELECT digest,result FROM requests WHERE origin=? AND id=?', (origin, request)).fetchone()
                            if old:
                                if old[0] != fingerprint:
                                    raise MissionConflict('Request ID was reused for different work.')
                                return json.loads(old[1])
                            inspected = self._load(conn, payload.get('run_id'), origin)
                            self._mission(origin, payload)
                            if inspected['mission_id'] != payload['mission_id']:
                                raise MissionError('Run does not belong to this mission.')
                            if inspected['status'] not in {'needs_attention', 'stopped'} or not inspected.get('schedule_id'):
                                raise MissionConflict('Only an interrupted saved schedule can be recovered; active admission was not inspected.')
                        if inspected['options'].get('strategy') == 'swarm':
                            if _runtime_state(inspected, self.root) != 'dead':
                                raise MissionConflict('Original coordinator ownership is live or unknown; no child journals were inspected.')
                            with _worker_lease(self.root, inspected):
                                resume_recovery = await _io(_recovery, inspected, self.root)
                with self._transaction() as conn:
                    old = conn.execute('SELECT digest,result FROM requests WHERE origin=? AND id=?', (origin, request)).fetchone()
                    if old:
                        if old[0] != fingerprint:
                            raise MissionConflict('Request ID was reused for different work.')
                        return json.loads(old[1])
                    self._mission(origin, payload)
                    if resume_recovery is not None and not resume_recovery.get('available'):
                        raise MissionConflict(resume_recovery.get('reason') or 'Saved child schedules are unavailable; leave unfinished after review.')
                    if action == 'start':
                        row = conn.execute('SELECT body FROM previews WHERE id=? AND origin=?', (payload.get('preview_id'), origin)).fetchone()
                        if not row:
                            raise MissionError('Launch preview not found.')
                        preview = json.loads(row[0])
                        if (preview['plan_sha256'] != payload.get('plan_sha256') or
                                preview['mission_id'] != payload['mission_id'] or
                                preview['expected_revision'] != payload['expected_revision']):
                            raise MissionConflict('Launch must match the reviewed preview.')
                        for (body,) in conn.execute('SELECT body FROM runs WHERE origin=?', (origin,)):
                            existing = json.loads(body)
                            if existing['status'] in ACTIVE or (existing['status'] == 'unfinished' and _runtime_state(existing, self.root) == 'alive'):
                                raise MissionConflict('This workspace already has an active or unresolved mission.')
                        rid = uuid.uuid4().hex
                        base = self.root / rid
                        base.mkdir(mode=0o700)
                        execution = base / 'workspace'
                        baseline = None
                        run = {'run_id': rid, 'mission_id': payload['mission_id'], 'mission_revision': payload['expected_revision'],
                               'origin_workspace': origin, 'execution_workspace': str(execution),
                               'execution_project': project_key(str(execution)), 'source_digest': preview['source']['source_digest'],
                               'baseline': baseline, 'plan': preview['plan'], 'options': preview['options'],
                               'plan_sha256': preview['plan_sha256'], 'status': 'preparing', 'owner': self.owner,
                               'host_pid': os.getpid(), 'host_start_ticks': _process_ticks(os.getpid()), 'attempt_id': uuid.uuid4().hex,
                               'session_id': session_id, 'created_at': time.time(), 'events': [], 'permissions': [],
                               'receipts': {}, 'last_seq': 0, 'schedule_id': None, 'pid': None}
                        if guard:
                            guard()
                        self._save(conn, run)
                        result = self._result(run)
                        conn.execute('INSERT INTO requests VALUES(?,?,?,?)', (origin, request, fingerprint, json.dumps(result)))
                    else:
                        run = self._load(conn, payload.get('run_id'), origin)
                        if run['mission_id'] != payload['mission_id']:
                            raise MissionError('Run does not belong to this mission.')
                        if action == 'abandon':
                            if run['status'] not in ACTIVE - {'preparing', 'integrating'}:
                                raise MissionConflict('Only unfinished active records can be left unfinished.')
                            if run['run_id'] in self.workers:
                                raise MissionConflict('Stop the owned worker before leaving its work unfinished.')
                            if payload.get('acknowledge_runtime_uncertainty') is not True:
                                raise MissionError('Acknowledge that this does not stop an unconfirmed process.')
                            run['abandon_note'] = _string(payload.get('note'), 'review note', 8192)
                            run['runtime_state'] = _runtime_state(run, self.root)
                            run['runtime_unconfirmed'] = run['runtime_state'] != 'dead'
                            run['status'] = 'unfinished'
                            _admission(self.root, run, False)
                            run['reason'] = 'Left unfinished by explicit review. Saved files and evidence remain; no process was stopped.'
                        elif action == 'integrate':
                            if run['status'] != 'accepted':
                                raise MissionConflict('Only an accepted managed run can integrate.')
                            if guard:
                                guard()
                            run['status'] = 'integrating'
                            run['integration_request_id'] = request
                            run['host_pid'] = os.getpid()
                            run['host_start_ticks'] = _process_ticks(os.getpid())
                            run['owner'] = self.owner
                        else:
                            worker = self.workers.get(run['run_id'])
                            if not worker:
                                if action != 'resume' or run['status'] not in {'needs_attention', 'stopped'} or not run.get('schedule_id'):
                                    raise MissionConflict('Process is not owned. Review interrupted work; nothing was replayed.')
                                if _runtime_state(run, self.root) == 'alive':
                                    raise MissionConflict('The original worker process is still alive; recovery was not started.')
                                with _worker_lease(self.root, run):
                                    note = _string(payload.get('note'), 'recovery note', 8192)
                                    reports = {}
                                    for key in ('reconciled_actions', 'reconciled_checks'):
                                        value = payload.get(key, {})
                                        if not isinstance(value, dict) or len(value) > 128:
                                            raise MissionError('Recovery reports must map exact saved IDs to review notes.')
                                        reports[key] = {_string(k, 'saved action/check ID', 256): _string(v, 'reconciliation note', 4096) for k, v in value.items()}
                                    path = self.root / run['run_id'] / 'manifest.json'
                                    manifest = json.loads(path.read_text(encoding='utf-8'))
                                    if manifest['plan'] != run['plan'] or manifest['options'] != run['options']:
                                        raise MissionConflict('Saved launch manifest changed; recovery refused.')
                                    run['attempt_id'] = uuid.uuid4().hex
                                    manifest['attempt_id'] = run['attempt_id']
                                    _admission(self.root, run, True)
                                    manifest['resume'] = {'schedule_id': run['schedule_id'], 'note': note, **reports}
                                    recovery_path = path.with_name('resume-' + uuid.uuid4().hex + '.json')
                                    recovery_path.write_text(json.dumps(manifest), encoding='utf-8')
                                    recovery_path.chmod(0o600)
                                    path = recovery_path
                                    run['owner'] = self.owner
                                    run['host_pid'] = os.getpid()
                                    run['host_start_ticks'] = _process_ticks(os.getpid())
                                    run['status'] = 'starting'
                                    run['last_seq'] = 0
                                    run['permissions'] = []
                                    run['recovery_attempts'] = run.get('recovery_attempts', 0) + 1
                                    relaunch = True
                            if action == 'resume' and not relaunch and run['status'] != 'paused':
                                raise MissionConflict('Only a live paused run can resume. Lost runs require reviewed recovery.')
                            if action == 'pause' and run['status'] != 'running':
                                raise MissionConflict('Only a running mission can pause.')
                            if action == 'permission':
                                permission = next((p for p in run['permissions'] if p.get('permission_id') == payload.get('permission_id')), None)
                                if not permission or payload.get('decision') not in {'allow', 'deny'}:
                                    raise MissionConflict('Permission request is unavailable or decision is invalid.')
                            run['pending_command'] = {'action': action, 'request_id': request}
                        self._save(conn, run)
                        result = self._result(run)
                        conn.execute('INSERT INTO requests VALUES(?,?,?,?)', (origin, request, fingerprint, json.dumps(result)))
                # IO happens after committing an exclusive origin/run intent. Reads stay available.
                if action == 'start':
                    try:
                        baseline = await _io(copies.snapshot, origin, execution, run['source_digest'], archive=base / 'baseline')
                        if guard:
                            guard()
                        self._mission(origin, payload)
                        state = base / 'state'
                        state.mkdir(mode=0o700)
                        manifest = {k: run[k] for k in ('run_id', 'mission_id', 'origin_workspace', 'execution_workspace', 'source_digest', 'plan', 'options')}
                        manifest.update(version=1, state_dir=str(state))
                        _json_file(state / 'manifest.json', manifest)
                        manifest['attempt_id'] = run['attempt_id']
                        path = base / 'manifest.json'
                        _json_file(path, manifest)
                        with self._transaction() as conn:
                            current = self._load(conn, run['run_id'], origin)
                            if current['status'] != 'preparing' or current['owner'] != self.owner or current['attempt_id'] != run['attempt_id']:
                                raise MissionConflict('Launch intent changed before snapshot admission.')
                            run['baseline'], run['status'] = baseline, 'starting'
                            _admission(self.root, run, True)
                            self._save(conn, run)
                            conn.execute('UPDATE requests SET result=? WHERE origin=? AND id=?', (json.dumps(self._result(run)), origin, request))
                    except BaseException:
                        with self._transaction() as conn:
                            current = self._load(conn, run['run_id'], origin)
                            if current['status'] in {'preparing', 'starting'} and current['owner'] == self.owner:
                                current['status'] = 'launch_failed'
                                current['reason'] = 'Snapshot admission failed. No worker was launched.'
                                self._save(conn, current)
                                conn.execute('UPDATE requests SET result=? WHERE origin=? AND id=?', (json.dumps(self._result(current)), origin, request))
                        raise
                if action == 'integrate':
                    journal = self.root / run['run_id'] / ('integration-' + request)
                    try:
                        if not await _io(_verified, run, self.root):
                            raise MissionConflict('Managed completion proof is no longer valid.')
                        if guard:
                            guard()
                        await _io(copies.integrate, origin, run['execution_workspace'], run['baseline'], payload.get('review_sha256'), journal,
                                  [p for task in run['plan']['tasks'] for p in task['allowed_paths']], checked_digest=run['receipts']['workspace_digest'])
                        with self._transaction() as conn:
                            current = self._load(conn, run['run_id'], origin)
                            if current['status'] != 'integrating' or current.get('integration_request_id') != request:
                                raise MissionConflict('Integration intent changed; inspect its retained journal.')
                            run['status'] = 'integrated'
                            run['integration_journal'] = str(journal)
                            self._save(conn, run)
                            conn.execute('UPDATE requests SET result=? WHERE origin=? AND id=?', (json.dumps(self._result(run)), origin, request))
                    except BaseException:
                        with self._transaction() as conn:
                            current = self._load(conn, run['run_id'], origin)
                            if current['status'] == 'integrating' and current.get('integration_request_id') == request:
                                current['status'] = 'needs_attention'
                                current['reason'] = 'Integration did not finish normally. Review retained journal and original files before continuing.'
                                current['integration_journal'] = str(journal)
                                self._save(conn, current)
                                conn.execute('UPDATE requests SET result=? WHERE origin=? AND id=?', (json.dumps(self._result(current)), origin, request))
                        raise
                if action == 'start' or relaunch:
                    try:
                        candidate = self.worker_factory(path)
                        worker = await candidate if inspect.isawaitable(candidate) else candidate
                        self.workers[run['run_id']] = worker
                        run['pid'] = getattr(worker, 'pid', None)
                        run['proc_start_ticks'] = _process_ticks(run['pid'])
                        with self._transaction() as conn:
                            self._save(conn, run)
                        self.readers[run['run_id']] = asyncio.create_task(self._consume(run, worker))
                    except Exception:
                        with self._transaction() as conn:
                            run['status'] = 'launch_failed'
                            run['reason'] = 'Worker launch failed. No retry was started.'
                            self._save(conn, run)
                        raise
                elif action not in {'integrate', 'abandon'}:
                    command = {k: v for k, v in payload.items() if k in {'request_id', 'note', 'reconciled_actions', 'reconciled_checks', 'permission_id', 'decision'}}
                    if action == 'permission':
                        command['allowed'] = payload['decision'] == 'allow'
                        command['request_id'] = payload['permission_id']
                    await worker.send(action, command, run['run_id'])
                return self._result(run)

    async def _consume(self, initial, worker):
        run_id, origin = initial['run_id'], initial['origin_workspace']
        terminal_seen = False
        try:
            async for frame in worker.events():
                if terminal_seen:
                    continue  # a verified terminal result ends this attempt's state authority
                if len(json.dumps(frame, allow_nan=False)) > MAX_FRAME:
                    raise MissionError('Worker event exceeds its size limit.')
                if not isinstance(frame, dict) or set(frame) != {'kind', 'run_id', 'seq', 'data'}:
                    raise MissionError('Invalid worker event envelope.')
                if frame['run_id'] != run_id or type(frame['seq']) is not int or not isinstance(frame['data'], dict):
                    raise MissionError('Invalid worker event identity.')
                async with self.lock:
                    with self._transaction() as conn:
                        run = self._load(conn, run_id, origin, reconcile=False)
                    if run.get('attempt_id') != initial.get('attempt_id'):
                        break
                    if frame['seq'] != run['last_seq'] + 1:
                        raise MissionError('Worker event sequence is not contiguous.')
                    abandoned = run['status'] == 'unfinished'
                    run['last_seq'] = frame['seq']
                    run['events'] = (run['events'] + [frame])[-200:]
                    data = frame['data']
                    if frame['kind'] == 'ready':
                        if data.get('workspace') != run['execution_workspace'] or data.get('project') != run['execution_project']:
                            raise MissionError('Worker started in an unexpected workspace.')
                        run['status'] = 'running'
                        run['worker_session_id'] = data.get('session_id')
                        if data.get('strategy') == 'swarm':
                            run['schedule_id'] = run['run_id']
                    elif frame['kind'] == 'coordination':
                        run['coordination'] = data
                    elif frame['kind'] == 'checkpoint':
                        run['schedule_id'] = _string(data.get('schedule_id'), 'schedule ID')
                        run['checkpoint'] = data
                    elif frame['kind'] == 'state':
                        if data.get('status') in {'running', 'paused', 'stopped'}:
                            run['status'] = data['status']
                            if run['status'] == 'stopped':
                                run['permissions'] = []
                        elif data.get('status') == 'pause_requested':
                            run['status'] = 'pausing'
                    elif frame['kind'] == 'paused':
                        run['status'] = 'paused'
                    elif frame['kind'] == 'resumed':
                        run['status'] = 'running'
                    elif frame['kind'] == 'control_ack':
                        run.pop('pending_command', None)
                        if data.get('status') == 'pause_requested':
                            run['status'] = 'pausing'
                        if data.get('status') in {'paused', 'running', 'stopping'}:
                            run['status'] = data['status']
                        if data.get('action') == 'permission':
                            run['permissions'] = [p for p in run['permissions'] if p.get('permission_id', p.get('request_id')) != data.get('request_id')]
                    elif frame['kind'] == 'permission':
                        data['permission_id'] = _string(data.get('permission_id', data.get('request_id')), 'permission ID')
                        run['permissions'] = (run['permissions'] + [data])[-32:]
                    elif frame['kind'] == 'result':
                        status = 'accepted' if data.get('status') == 'done' and data.get('accepted') is True else data.get('status')
                        run['schedule_id'] = data.get('schedule_id')
                        if status in {'need_input', 'unverified', 'error', 'budget', 'done'}:
                            status = 'needs_attention'
                        if status not in TERMINAL | {'needs_attention'}:
                            raise MissionError('Unknown managed runner terminal status.')
                        receipts = data.get('completion_evidence', {})
                        if status == 'accepted' and (not run['schedule_id'] or not isinstance(receipts, dict) or not receipts):
                            raise MissionError('Accepted result lacks managed receipts.')
                        run['status'], run['receipts'] = status, receipts
                        run['permissions'] = []
                        run['result'] = data
                        run['recovery'] = data.get('recovery', {})
                        if status == 'accepted' and not await _io(_verified, run, self.root):
                            raise MissionError('Managed completion evidence is not valid.')
                    if abandoned:
                        run['status'] = 'unfinished'
                    with self._transaction() as conn:
                        current = self._load(conn, run_id, origin, reconcile=False)
                        if current.get('attempt_id') != initial.get('attempt_id'):
                            break
                        if current['status'] == 'unfinished':
                            run['status'] = 'unfinished'
                        self._save(conn, run)
                        if frame['kind'] == 'result':
                            terminal_seen = True
        except asyncio.CancelledError:
            raise
        except Exception:
            with self._transaction() as conn:
                run = self._load(conn, run_id, origin, reconcile=False)
                if terminal_seen or run.get('attempt_id') != initial.get('attempt_id') or run['status'] in {'accepted', 'integrating', 'integrated'}:
                    return
                if run['status'] != 'unfinished':
                    run['status'] = 'needs_attention'
                run['reason'] = 'Worker transport failed. Review its saved state; no work was replayed.'
                self._save(conn, run)
        finally:
            with self._transaction() as conn:
                run = self._load(conn, run_id, origin, reconcile=False)
                if not terminal_seen and run.get('attempt_id') == initial.get('attempt_id') and run['status'] in ACTIVE - {'integrating'}:
                    run['status'] = 'needs_attention'
                    run['reason'] = 'Worker disconnected before an accepted terminal result.'
                    self._save(conn, run)
            if self.workers.get(run_id) is worker:
                self.workers.pop(run_id, None)
            await worker.close()

    async def close(self):
        async with self.lock:
            if self.closed:
                return
            self.closed = True
            for worker in list(self.workers.values()):
                await worker.close()
            for task in list(self.readers.values()):
                if not task.done():
                    task.cancel()
            await asyncio.gather(*self.readers.values(), return_exceptions=True)
            os.close(self.root_fd)
