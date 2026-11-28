"""Reviewed, isolated evaluations. Never starts training or changes harness policy."""
from __future__ import annotations

import ast
import asyncio
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
import uuid

from .harness_eval import grade, load_cases
from .evaluation_html import unsafe_report_css
from .missions import MissionConflict, MissionError

TERMINAL = frozenset({'completed', 'failed', 'stopped', 'interrupted'})
FRONTIERS = frozenset({'anthropic', 'codex', 'grok', 'gemini', 'antigravity', 'copilot'})
AGENT_CASES = [
    {'id': 'repair', 'title': 'Repair a boundary condition', 'output': 'shipping.py',
     'goal': 'Fix shipping.py so orders of exactly 50 also ship free. Preserve all other source behavior and change only the comparison operator.',
     'files': {'shipping.py': 'def shipping(total):\n    return 0 if total > 50 else 5\n'}},
    {'id': 'csv', 'title': 'Produce exact structured totals', 'output': 'totals.json',
     'goal': 'Read sales.csv and write totals.json: object with totals (decimal strings by region), rows (all source rows), excluded (blank amount rows). Exclude blank amounts and preserve quoted names.',
     'files': {'sales.csv': 'region,amount\n"North, Central",10.10\nSouth,20.00\n"North, Central",2.20\nSouth,\n'}},
    {'id': 'artifact', 'title': 'Generate an accessible artifact', 'output': 'report.html',
     'goal': 'Read brief.txt and create a standalone HTML report.html, without external resources or scripts. Include an h1 containing the project name, a table of the supplied metrics with column headers, and a paragraph describing the delivery deadline. Use lang="en" on the html element.',
     'files': {'brief.txt': 'Project: Cedar\nDeadline: 2026-11-15\nMetrics: Completed 12; Remaining 3\n'}},
]


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat()


def _text(value, label, maximum=256):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or '\0' in value:
        raise MissionError('A bounded ' + label + ' is required.')
    return value


def _fields(payload, allowed, required=()):
    if not isinstance(payload, dict) or set(payload) - set(allowed) or not set(required) <= set(payload):
        raise MissionError('Unknown or missing evaluation fields.')


def _source_version(kind):
    root = Path(__file__).parent
    # A change to a tool, transport or reviewer invalidates baseline compatibility.
    paths = sorted(root.rglob('*.py')) + [root / 'eval_fixtures/harness_cases.json']
    return _hash({'kind': kind, 'source': {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}})


def _catalog():
    return [
        {'id': 'native-cpu-v1', 'title': 'Native software checks', 'kind': 'software_check',
         'description': 'Five actual native-tool fixture procedures; no model quality is measured.',
         'cases': [{'id': c['id'], 'title': c['id'].replace('-', ' ').capitalize()} for c in load_cases()],
         'available': True, 'reason': ''},
        {'id': 'frontier-files-v1', 'title': 'Frontier file tasks', 'kind': 'agent_evaluation',
         'description': 'Three isolated agent tasks with checked execution, independent review and host semantic grading. Uses your selected provider account.',
         'cases': [{'id': c['id'], 'title': c['title']} for c in AGENT_CASES],
         'available': True, 'reason': ''},
        {'id': 'improvement-files-v1', 'title': 'Harness improvement experiment',
         'kind': 'improvement_experiment',
         'description': 'Compare bounded text guidance against the baseline on fixed development and held-out tasks. Uses the selected provider account; changes require explicit adoption.',
         'cases': [], 'available': True, 'reason': ''},
        {'id': 'tool-action-comparison-v1', 'title': 'Auto versus Action mode',
         'kind': 'action_comparison', 'description': 'Matched isolated tasks with Auto and required tool calls, explicit Ask/Finish and host grading. Uses the selected model; never loads one or changes defaults.',
         'cases': [], 'available': True, 'reason': ''},
        {'id': 'training-log', 'title': 'Watch a training metrics log', 'kind': 'training',
         'description': 'Read an existing workspace JSONL log. Controls affect this monitor only; no training process is launched or changed.',
         'cases': [], 'available': True, 'reason': ''},
    ]


class EvaluationsService:
    """One owner per private registry; retries and launch admission are serialized."""

    def __init__(self, root=None, worker_factory=None, *, adoption_store=None):
        self.root = Path(os.path.abspath(root or Path(os.environ.get('XDG_STATE_HOME',
            str(Path.home() / '.local/state'))) / 'dream/evaluations'))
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
            if os.fstat(fd).st_uid != os.geteuid():
                raise MissionError('Evaluation storage must belong to this user.')
            os.fchmod(fd, 0o700)
            self.root_fd = os.dup(fd)
        finally:
            os.close(fd)
        self.lease = os.open('owner.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=self.root_fd)
        try:
            info = os.fstat(self.lease)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                raise OSError('Unsafe evaluation lease')
            os.fchmod(self.lease, 0o600)
            fcntl.flock(self.lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.lease)
            os.close(self.root_fd)
            raise MissionConflict('Evaluation storage is already in use.') from None
        handle = os.open('registry.sqlite3', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=self.root_fd)
        info = os.fstat(handle)
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid():
            os.fchmod(handle, 0o600)
        os.close(handle)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            os.close(self.lease)
            os.close(self.root_fd)
            raise MissionError('Unsafe evaluation registry.')
        self.db = f'/proc/self/fd/{self.root_fd}/registry.sqlite3'
        self.lock = asyncio.Lock()
        self.worker_factory = worker_factory
        self.adoption_store = adoption_store
        self.tasks, self.workers, self.gates, self.live = {}, {}, {}, {}
        self.closed = False
        with self._transaction() as conn:
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,workspace TEXT NOT NULL,body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS previews(id TEXT PRIMARY KEY,workspace TEXT NOT NULL,session TEXT NOT NULL,body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS requests(scope TEXT NOT NULL,id TEXT NOT NULL,digest TEXT NOT NULL,run_id TEXT NOT NULL,PRIMARY KEY(scope,id));
            ''')
            for rid, body in conn.execute('SELECT id,body FROM runs').fetchall():
                run = json.loads(body)
                if run['status'] not in TERMINAL:
                    run['status'] = 'interrupted'
                    self._event(run, 'interrupted', 'Monitor ownership ended. Nothing was replayed.')
                    conn.execute('UPDATE runs SET body=? WHERE id=?', (json.dumps(run), rid))

    @contextmanager
    def _transaction(self):
        conn = sqlite3.connect(self.db, timeout=1)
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

    def _save(self, run):
        with self._transaction() as conn:
            conn.execute('INSERT OR REPLACE INTO runs VALUES (?,?,?)',
                         (run['id'], run['workspace'], json.dumps(run, allow_nan=False)))

    def _get(self, rid, workspace):
        _text(rid, 'run ID')
        if rid in self.live:
            run = self.live[rid]
        else:
            with self._transaction() as conn:
                row = conn.execute('SELECT body FROM runs WHERE id=? AND workspace=?', (rid, workspace)).fetchone()
            if not row:
                raise MissionError('Evaluation run not found in this workspace.')
            run = json.loads(row[0])
        if run['workspace'] != workspace:
            raise MissionError('Evaluation run not found in this workspace.')
        return run

    def _event(self, run, kind, message, case_id=None, tool=None):
        seq = run.get('last_seq', 0) + 1
        run['last_seq'] = seq
        run.setdefault('events', []).append({'seq': seq, 'at': _now(), 'kind': kind,
                                             'message': message, 'case_id': case_id, 'tool': tool})
        run['events'] = run['events'][-1000:]

    def _public(self, run, *, detail=True):
        omitted = {'workspace', 'session_id', 'plan_hash', 'last_seq', 'started_monotonic'}
        if not detail:
            omitted |= {'cases', 'events', 'training'}
        result = json.loads(json.dumps({k: v for k, v in run.items()
            if k not in omitted}))
        for case in result.get('cases', []):
            case.pop('_completion', None)
        result['counts'] = {'total': len(run['cases']),
            'passed': sum(c['status'] == 'passed' for c in run['cases']),
            'failed': sum(c['status'] == 'failed' for c in run['cases']),
            'completed': sum(c['status'] in {'passed', 'failed'} for c in run['cases'])}
        active = run['id'] in self.tasks and not self.tasks[run['id']].done()
        result['capabilities'] = {'pause': active and run['status'] == 'running' and not run.get('pause_requested'),
            'resume': active and run['status'] == 'paused',
            'stop': active and run['status'] not in TERMINAL | {'stopping'}}
        if run['status'] not in TERMINAL and 'started_monotonic' in run:
            result['elapsed_seconds'] = round(time.monotonic() - run['started_monotonic'], 3)
        return result

    def _plan(self, payload, workspace=None):
        _fields(payload, {'suite_id', 'selection', 'limits', 'source', 'request_id', 'experiment'}, {'suite_id'})
        suite = next((s for s in _catalog() if s['id'] == payload['suite_id']), None)
        if suite is None:
            raise MissionError('Unknown evaluation suite.')
        kind = suite['kind']
        plan = {'suite_id': suite['id'], 'kind': kind, 'suite_version': _source_version(kind),
                'cases': suite['cases'], 'selection': {}, 'limits': {}, 'source': {}}
        case_count = len(suite['cases'])
        if kind == 'improvement_experiment':
            from .improvement_experiments import validate_options, initial_state, budget_case_count, fixture_version, scheduled_cases
            options = validate_options(payload.get('experiment', {}))
            plan['experiment'] = initial_state(options)
            plan['cases'] = scheduled_cases(options)
            plan['fixture_version'] = fixture_version()
            case_count = budget_case_count(options)
        elif kind == 'action_comparison':
            from .action_evaluations import configure
            plan.update(configure(payload))
        elif 'experiment' in payload:
            raise MissionError('Experiment options require the improvement experiment suite.')
        if kind in {'agent_evaluation', 'improvement_experiment'}:
            selection = payload.get('selection', {})
            _fields(selection, {'provider', 'model', 'profile', 'reasoning_effort'}, {'provider', 'model', 'profile'})
            if selection['provider'] not in FRONTIERS or selection['profile'] not in {'lean', 'balanced', 'frontier'}:
                raise MissionError('Select a frontier provider and explicit runtime profile.')
            _text(selection['model'], 'model')
            if selection.get('reasoning_effort') not in {None, 'none', 'off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'}:
                raise MissionError('Unknown reasoning effort.')
            from .core.profiles import resolve_profile
            from .core.providers import get_provider
            plan['selection'] = dict(selection)
            plan['runtime_profile'] = asdict(resolve_profile(get_provider(selection['provider']), selection['profile'], model=selection['model']))
            if kind == 'improvement_experiment' and self.adoption_store is not None and workspace is not None:
                from .improvement_store import load_guidance
                status = self.adoption_store.status(workspace, selection)
                active = load_guidance(workspace, selection, plan['runtime_profile'], root=self.adoption_store.root)
                plan['experiment'] = initial_state(options, active['bundle'] if active else None)
                plan['experiment']['baseline_adoption_revision'] = status['revision']
            limits = payload.get('limits', {})
            _fields(limits, {'max_dispatches_per_case', 'max_wall_seconds_per_case'})
            limits = {'max_dispatches_per_case': 8, 'max_wall_seconds_per_case': 180, **limits}
            for key, cap in [('max_dispatches_per_case', 32), ('max_wall_seconds_per_case', 900)]:
                if type(limits[key]) is not int or not 1 <= limits[key] <= cap:
                    raise MissionError('Evaluation budget is out of bounds.')
            plan['limits'] = {**limits, 'total_max_dispatches': limits['max_dispatches_per_case'] * case_count,
                              'total_max_wall_seconds': (limits['max_wall_seconds_per_case'] + 15) * case_count,
                              'max_cases': case_count,
                              'worker_shutdown_allowance_seconds_per_case': 15,
                              'dispatch_unit': 'PhaseRunner dispatch, not raw provider HTTP requests'}
        elif kind != 'action_comparison' and (payload.get('selection') or payload.get('limits')):
            raise MissionError('Model selection and provider budgets apply only to agent evaluations.')
        if kind == 'training':
            source = payload.get('source', {})
            _fields(source, {'path'}, {'path'})
            plan['source'] = {'path': _text(source['path'], 'relative metrics path', 4096)}
            plan['control_scope'] = 'monitor'
        elif payload.get('source'):
            raise MissionError('Only training monitors accept a metrics source.')
        return plan

    async def dispatch(self, action, payload, *, workspace, session_id, guard=lambda: None):
        workspace = str(Path(workspace).resolve())
        _text(session_id, 'conversation identity')
        guard()
        async with self.lock:
            guard()
            if self.closed:
                raise MissionConflict('Evaluation service is closed.')
            if action == 'catalog':
                _fields(payload, set())
                return {'suites': _catalog(), 'capabilities': {'training': True, 'training_launch': False,
                        'optimization': True, 'training_monitor': True}}
            if action == 'runs':
                _fields(payload, set())
                with self._transaction() as conn:
                    rows = conn.execute('SELECT body FROM runs WHERE workspace=? ORDER BY rowid DESC LIMIT 100', (workspace,)).fetchall()
                return {'runs': [self._public(self.live.get((r := json.loads(row[0]))['id'], r), detail=False) for row in rows]}
            if action == 'status':
                _fields(payload, {'run_id'}, {'run_id'})
                return {'run': self._public(self._get(payload['run_id'], workspace))}
            if action == 'compare':
                _fields(payload, {'baseline_id', 'candidate_id'}, {'baseline_id', 'candidate_id'})
                return {'comparison': self._compare(self._get(payload['baseline_id'], workspace),
                                                    self._get(payload['candidate_id'], workspace))}
            if action == 'preview':
                plan = self._plan(payload, workspace=workspace)
                if plan['kind'] == 'training':
                    from .evaluation_training import TrainingLogMonitor
                    monitor = TrainingLogMonitor(workspace, plan['source']['path'])
                    monitor.close()
                guard()
                pid = uuid.uuid4().hex
                body = {'plan': plan, 'expires': time.time() + 600}
                with self._transaction() as conn:
                    conn.execute('DELETE FROM previews WHERE rowid NOT IN (SELECT rowid FROM previews ORDER BY rowid DESC LIMIT 100)')
                    conn.execute('INSERT INTO previews VALUES (?,?,?,?)', (pid, workspace, session_id, json.dumps(body)))
                return {'preview_id': pid, 'plan_sha256': _hash(plan), 'plan': plan}
            if action not in {'start', 'control'}:
                raise MissionError('Unknown evaluation operation.')
            allowed = {'preview_id', 'plan_sha256', 'request_id'} if action == 'start' else {'run_id', 'action', 'request_id'}
            _fields(payload, allowed, allowed)
            request_id = _text(payload['request_id'], 'request identity', 128)
            scope = _hash([workspace, session_id])
            digest = _hash([action, payload])
            with self._transaction() as conn:
                previous = conn.execute('SELECT digest,run_id FROM requests WHERE scope=? AND id=?', (scope, request_id)).fetchone()
            if previous:
                if previous[0] != digest:
                    raise MissionConflict('Request identity was already used for different evaluation work.')
                return {'run': self._public(self._get(previous[1], workspace))}
            if action == 'control':
                run = self._get(payload['run_id'], workspace)
                if run['session_id'] != session_id:
                    raise MissionConflict('This evaluation belongs to another conversation.')
                operation = payload['action']
                if operation not in {'pause', 'resume', 'stop'}:
                    raise MissionError('Unknown evaluation control.')
                if not self._public(run)['capabilities'][operation]:
                    raise MissionConflict('This control is not available for the current evaluation state.')
                guard()
                # Save the request before sending commands: reconnect/retry cannot repeat control.
                with self._transaction() as conn:
                    conn.execute('INSERT INTO requests VALUES (?,?,?,?)', (scope, request_id, digest, run['id']))
                if operation == 'stop':
                    run['status'] = 'stopping'
                    run['stop_requested'] = True
                    self._event(run, 'stopping', 'Stopping the owned evaluation monitor and worker.')
                    self._save(run)
                    if 'started_monotonic' in run:
                        self.tasks[run['id']].cancel()
                elif operation == 'pause':
                    run['pause_requested'] = True
                    self.gates[run['id']].clear()
                    self._event(run, 'pause_requested', 'Pause requested; the current bounded case may finish before pausing.')
                    if run['kind'] == 'software_check' and run['id'] in self.workers:
                        await self.workers[run['id']].send('pause', {'request_id': request_id}, run['id'])
                else:
                    run['pause_requested'] = False
                    run['status'] = 'running'
                    self.gates[run['id']].set()
                    if run['kind'] == 'software_check' and run['id'] in self.workers:
                        await self.workers[run['id']].send('resume', {'request_id': request_id}, run['id'])
                    self._event(run, 'resumed', 'Evaluation monitor resumed.')
                self._save(run)
                return {'run': self._public(run)}
            with self._transaction() as conn:
                row = conn.execute('SELECT body FROM previews WHERE id=? AND workspace=? AND session=?',
                                   (payload['preview_id'], workspace, session_id)).fetchone()
            if not row:
                raise MissionConflict('Review a fresh evaluation preview first.')
            preview = json.loads(row[0])
            plan = preview['plan']
            if preview['expires'] < time.time() or payload['plan_sha256'] != _hash(plan):
                raise MissionConflict('Evaluation preview expired or changed; review again.')
            if plan['suite_version'] != _source_version(plan['kind']):
                raise MissionConflict('Evaluation implementation changed after preview; review again.')
            if sum(not t.done() for t in self.tasks.values()) >= 2:
                raise MissionConflict('Two evaluations are already active. Stop or wait before starting another.')
            guard()
            rid = uuid.uuid4().hex
            run = {'id': rid, 'suite_id': plan['suite_id'], 'suite_version': plan['suite_version'],
                'kind': plan['kind'], 'status': 'preparing', 'created_at': _now(), 'selection': plan['selection'],
                'limits': plan['limits'], 'source': plan['source'], 'workspace': workspace, 'session_id': session_id,
                'runtime_profile': plan.get('runtime_profile'), 'plan_hash': _hash(plan),
                'elapsed_seconds': 0, 'usage': {'input_tokens': None, 'output_tokens': None, 'cost': None},
                'cases': [{**c, 'status': 'pending', 'checks': [], 'artifacts': []} for c in plan['cases']],
                'events': [], 'control_scope': 'monitor' if plan['kind'] == 'training' else 'evaluation',
                'pause_requested': False}
            if plan['kind'] == 'improvement_experiment':
                run['experiment'] = plan['experiment']
                run['fixture_version'] = plan['fixture_version']
            if plan['kind'] == 'action_comparison':
                run['experiment'] = plan['experiment']
                from .action_evaluations import summarize
                summarize(run)
            if plan['kind'] == 'training':
                run['training'] = {'points': [], 'source': plan['source'], 'truncated': False}
            self._event(run, 'prepared', 'Reviewed evaluation admitted; original workspace files are unchanged.')
            with self._transaction() as conn:
                conn.execute('INSERT INTO runs VALUES (?,?,?)', (rid, workspace, json.dumps(run)))
                conn.execute('INSERT INTO requests VALUES (?,?,?,?)', (scope, request_id, digest, rid))
                conn.execute('DELETE FROM previews WHERE id=?', (payload['preview_id'],))
            self.live[rid] = run
            self.gates[rid] = asyncio.Event()
            self.gates[rid].set()
            self.tasks[rid] = asyncio.create_task(self._execute(run))
            return {'run': self._public(run)}

    def _compare(self, baseline, candidate):
        reason = ''
        if baseline['kind'] == 'training' or candidate['kind'] == 'training':
            reason = 'Training logs describe external work; this view does not verify equivalent training conditions.'
        elif baseline['kind'] == 'improvement_experiment' or candidate['kind'] == 'improvement_experiment':
            reason = 'Use the matched candidate and held-out comparisons inside each improvement experiment.'
        elif baseline['kind'] == 'action_comparison' or candidate['kind'] == 'action_comparison':
            reason = 'Use the matched Auto and Action observations inside each action comparison.'
        elif baseline.get('source_changed') or candidate.get('source_changed'):
            reason = 'Harness source changed while an evaluation was running.'
        elif any(baseline[key] != candidate[key] for key in ('suite_id', 'suite_version', 'limits')):
            reason = 'Suite source version or evaluation budgets differ.'
        elif baseline['status'] not in {'completed', 'failed'} or candidate['status'] not in {'completed', 'failed'}:
            reason = 'Both evaluations must finish all cases before comparison.'
        elif any(c['status'] not in {'passed', 'failed'} for r in (baseline, candidate) for c in r['cases']):
            reason = 'At least one case has no completed observation.'
        rows = []
        if not reason:
            for a, b in zip(baseline['cases'], candidate['cases']):
                rows.append({'id': a['id'], 'title': a['title'], 'baseline': a['status'], 'candidate': b['status'],
                             'changed': a['status'] != b['status']})
        a, b = self._public(baseline), self._public(candidate)
        return {'compatible': not reason, 'reason': reason, 'baseline': a, 'candidate': b, 'case_results': rows,
                'deltas': {} if reason else {'passed': b['counts']['passed'] - a['counts']['passed'],
                    'elapsed_seconds': round(b['elapsed_seconds'] - a['elapsed_seconds'], 3)},
                'limitation': 'One observed run per selection. This is not a statistical model-quality ranking.'}

    async def _boundary(self, run):
        if not self.gates[run['id']].is_set():
            run['status'] = 'paused'
            self._event(run, 'paused', 'Paused at a case or monitoring boundary.')
            self._save(run)
            await self.gates[run['id']].wait()
        run['status'] = 'running'

    async def _execute(self, run):
        run['started_monotonic'] = time.monotonic()
        run['status'] = 'running'
        self._save(run)
        final_status = 'failed'
        try:
            if run.get('stop_requested'):
                raise asyncio.CancelledError
            if run['kind'] == 'software_check':
                await self._software(run)
            elif run['kind'] == 'agent_evaluation':
                await self._agents(run)
            elif run['kind'] == 'action_comparison':
                from .action_evaluations import run_comparison
                await run_comparison(self, run)
            elif run['kind'] == 'improvement_experiment':
                from .improvement_experiments import run_experiment
                await run_experiment(self, run)
            else:
                await self._training(run)
            if run['kind'] != 'training' and run['suite_version'] != _source_version(run['kind']):
                run['source_changed'] = True
                self._event(run, 'source_changed', 'Harness source changed during evaluation; baseline comparison is unavailable.')
            final_status = run['status'] if run['status'] in TERMINAL else (
                'failed' if any(c['status'] == 'failed' for c in run['cases']) else 'completed')
        except asyncio.CancelledError:
            final_status = 'stopped'
        except Exception as exc:
            final_status = 'failed'
            # Provider and file errors may include credentials or private content.
            self._event(run, 'error', 'Evaluation ended without verified completion (' + type(exc).__name__ + ').')
            for case in run['cases']:
                if case['status'] == 'running':
                    case['status'] = 'failed'
                    case['checks'].append({'name': 'execution', 'passed': False})
        finally:
            worker = self.workers.get(run['id'])
            if worker is not None:
                run['status'] = 'stopping'
                self._save(run)
                await worker.close()
                self.workers.pop(run['id'], None)
            run['status'] = final_status
            if final_status == 'stopped':
                for case in run['cases']:
                    if case['status'] == 'running':
                        case['status'] = 'stopped'
            if run['kind'] == 'improvement_experiment':
                from .improvement_experiments import refresh_recommendation
                refresh_recommendation(run)
            run['elapsed_seconds'] = round(time.monotonic() - run['started_monotonic'], 3)
            self._event(run, run['status'], 'Evaluation monitor finished: ' + run['status'] + '.')
            self._save(run)

    async def _frames(self, worker, expected):
        sequence = 0
        async for frame in worker.events():
            if (not isinstance(frame, dict) or frame.get('run_id') != expected
                    or type(frame.get('seq')) is not int or frame['seq'] != sequence + 1 or sequence >= 10000
                    or not isinstance(frame.get('data'), dict)
                    or not isinstance(frame.get('kind'), str)):
                raise MissionError('Invalid evaluation worker protocol.')
            sequence = frame['seq']
            yield frame['kind'], frame['data']

    async def _launch_worker(self, factory, argument):
        """Do not orphan a child when cancellation races subprocess creation."""
        starting = asyncio.create_task(factory(argument))
        try:
            return await asyncio.shield(starting)
        except asyncio.CancelledError:
            try:
                child = await starting
            except Exception:
                pass
            else:
                await child.close()
            raise

    async def _software(self, run):
        from .mission_runs import JsonWorker
        trusted = str(Path(__file__).resolve().parent.parent)
        bootstrap = 'import sys,runpy;sys.path.insert(0,' + repr(trusted) + ');runpy.run_module("dream.evaluation_worker",run_name="__main__")'
        env = {k: v for k, v in os.environ.items() if not k.startswith(('PYTHON', 'LD_', 'DYLD_'))}
        async def start(_):
            process = await asyncio.create_subprocess_exec(sys.executable, '-I', '-c', bootstrap, run['id'],
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                env=env, limit=65537)
            return JsonWorker(process, run['id'])
        worker = await self._launch_worker(start, None)
        process = worker.process
        self.workers[run['id']] = worker
        records = []
        complete = False
        async with asyncio.timeout(30) as watchdog:
            async for kind, data in self._frames(worker, run['id']):
                if kind in {'case_started', 'case_completed'}:
                    case = next((c for c in run['cases'] if c['id'] == data.get('id')), None)
                    if case is None:
                        raise MissionError('Unknown fixture result.')
                    if kind == 'case_started':
                        if case['status'] != 'pending':
                            raise MissionError('Repeated fixture start.')
                        case['status'] = 'running'
                    else:
                        if case['status'] != 'running':
                            raise MissionError('Unexpected fixture result.')
                        records.append(data)
                        graded = grade({'schema_version': 1, 'origin': 'offline-self-test',
                                        'run_id': run['id'], 'cases': records})
                        result = next(c for c in graded['cases'] if c['id'] == case['id'])
                        case['status'] = 'passed' if result['passed'] else 'failed'
                        case['checks'] = [{'name': 'native fixture evidence', 'passed': result['passed'],
                                           'failures': result['failures']}]
                        # Fixed native fixture output only; never owner data or model traces.
                        body = json.dumps(data['outputs'], sort_keys=True)
                        case['artifacts'] = [{'id': case['id'], 'name': 'Fixture output',
                            'sha256': hashlib.sha256(body.encode()).hexdigest(), 'text': body[:8192]}]
                        for call in data['tools']:
                            self._event(run, 'tool', 'Native fixture tool completed.', case['id'], call['name'])
                    self._event(run, kind, case['title'] + ': ' + case['status'], case['id'])
                elif kind == 'state' and data.get('status') == 'paused':
                    run['status'] = 'paused'
                    self._event(run, 'paused', 'Native checks paused before the next case.')
                elif kind == 'result':
                    complete = data.get('status') == 'completed'
                watchdog.reschedule(None if run['status'] == 'paused' else asyncio.get_running_loop().time() + 30)
                self._save(run)
        if not complete or process.returncode != 0 or any(c['status'] not in {'passed', 'failed'} for c in run['cases']):
            raise MissionError('Native fixture worker did not complete.')

    def _manifest(self, run, fixture, *, guidance=None):
        from .mission_execution import workspace_digest
        from .mission_worker import validate_manifest
        # Internal fixtures still cross a filesystem boundary: validate before writing.
        if not isinstance(fixture, dict) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,59}', str(fixture.get('id', ''))):
            raise MissionError('Invalid evaluation fixture identity.')
        for name in [fixture['output'], *fixture['files']]:
            if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', name):
                raise MissionError('Fixture files must have simple relative names.')
        case_root = self.root / run['id'] / fixture['id']
        case_root.mkdir(parents=True, mode=0o700)
        origin, workspace, state = (case_root / name for name in ('origin', 'workspace', 'state'))
        for directory in (origin, workspace, state):
            directory.mkdir(mode=0o700)
        for name, body in fixture['files'].items():
            (workspace / name).write_text(body, encoding='utf-8')
        attempt = uuid.uuid4().hex
        selection = run['selection']
        manifest = {'version': 1, 'run_id': run['id'] + '-' + fixture['id'], 'mission_id': 1,
            'origin_workspace': str(origin), 'execution_workspace': str(workspace),
            'state_dir': str(state), 'source_digest': workspace_digest(workspace), 'attempt_id': attempt,
            'options': {'provider': selection['provider'], 'model': selection['model'],
                'profile': selection['profile'], 'effort': selection.get('reasoning_effort'),
                'runtime_profile': run['runtime_profile'], 'mode': 'accept-edits', 'concurrency': 1,
                'limits': {'max_dispatches': run['limits']['max_dispatches_per_case'],
                           'max_wall_seconds': run['limits']['max_wall_seconds_per_case']}},
            'plan': {'goal': fixture['goal'], 'acceptance': 'Produce the requested file accurately.',
                'decisions': 'Use only the supplied isolated fixture. No network, shell, shared tools or owner files.',
                'tasks': [{'task_id': 1, 'title': fixture['title'], 'goal': fixture['goal'],
                    'contract': 'Create the requested output; preserve all other fixture files. Report completion only after inspecting the output.',
                    'depends_on': [], 'owner': 'evaluation-worker', 'allowed_paths': [fixture['output']],
                    'acceptance': [{'path': fixture['output'], 'min_bytes': 1}], 'commands': []}]}}
        if guidance is not None:
            from .improvement_store import validate_bundle
            manifest['evaluation_guidance'] = validate_bundle(guidance)
        validate_manifest(manifest)
        path = state / 'launch.json'
        path.write_text(json.dumps(manifest), encoding='utf-8')
        (state / 'admission.json').write_text(json.dumps({'attempt_id': attempt, 'admitted': True}), encoding='utf-8')
        return path, manifest

    async def _agents(self, run):
        for case, fixture in zip(run['cases'], AGENT_CASES):
            await self._agent_case(run, case, fixture)

    async def _agent_case(self, run, case, fixture, *, guidance=None, grader=None):
        """Run one owned child; host graders see output only after checked receipts."""
        from .mission_runs import JsonWorker
        from .mission_execution import verify_completion_evidence
        await self._boundary(run)
        case['status'] = 'running'
        self._event(run, 'case_started', case['title'], case['id'])
        self._save(run)
        path, manifest = self._manifest(run, fixture, guidance=guidance)
        result = None
        worker = None
        began = time.monotonic()
        try:
            async with asyncio.timeout(run['limits']['max_wall_seconds_per_case']):
                worker = await self._launch_worker(self.worker_factory or JsonWorker.start, path)
                self.workers[run['id']] = worker
                async for kind, data in self._frames(worker, manifest['run_id']):
                    if kind == 'result':
                        if result is not None:
                            raise MissionError('Duplicate completion result.')
                        result = data
                    elif kind == 'permission':
                        await worker.send('permission', {'request_id': uuid.uuid4().hex,
                            'permission_id': data.get('request_id'), 'allowed': False}, manifest['run_id'])
                        self._event(run, 'permission_denied', 'Action outside the evaluation scope was denied.', case['id'])
                    elif kind == 'event':
                        tool = data.get('name')
                        if not isinstance(tool, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,80}', tool):
                            tool = None
                        self._event(run, 'tool' if tool else 'progress',
                                    'Agent activity observed.', case['id'], tool)
                    elif kind in {'ready', 'error'}:
                        self._event(run, kind, 'Isolated agent ' + ('ready.' if kind == 'ready' else 'reported an error.'), case['id'])
                    self._save(run)
            # events() reaps the process. Never inspect journals while the worker is live.
            await worker.close()
            checked = bool(worker.process.returncode == 0 and result and result.get('status') == 'done'
                and verify_completion_evidence(Path(manifest['state_dir']), result.get('schedule_id'),
                                               result.get('completion_evidence')))
            case['checks'].append({'name': 'checked execution and independent review', 'passed': checked})
            if checked:
                checks, artifact = (grader or _grade_output)(fixture.get('grader_id', fixture['id']), Path(manifest['execution_workspace']), fixture['output'])
                case['checks'].extend(checks)
                if artifact is not None:
                    case['artifacts'].append(artifact)
                case['_completion'] = result['completion_evidence']
                case['evidence'] = {'schedule_id': result['schedule_id'],
                                    'completion_sha256': _hash(result['completion_evidence'])}
            case['status'] = 'passed' if checked and all(c['passed'] for c in case['checks']) else 'failed'
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            case['status'] = 'failed'
            case['checks'].append({'name': 'bounded isolated execution', 'passed': False,
                                   'reason': type(exc).__name__})
        finally:
            if worker is not None:
                await worker.close()
                self.workers.pop(run['id'], None)
            case['elapsed_seconds'] = round(time.monotonic() - began, 3)
        self._event(run, 'case_completed', case['title'] + ': ' + case['status'], case['id'])
        self._save(run)

    async def _training(self, run):
        from .evaluation_training import TrainingLogMonitor
        monitor = TrainingLogMonitor(run['workspace'], run['source']['path'])
        try:
            while True:
                await self._boundary(run)
                polling = asyncio.create_task(asyncio.to_thread(monitor.poll))
                try:
                    value = await asyncio.shield(polling)
                except asyncio.CancelledError:
                    # The reader owns descriptors until its bounded poll returns.
                    await polling
                    raise
                points = run['training']['points'] + value['points']
                run['training'].update(points=points[-2000:], source=value['source'],
                    reason=value.get('reason'), truncated=run['training']['truncated'] or len(points) > 2000)
                if value['points']:
                    self._event(run, 'metrics', str(len(value['points'])) + ' actual training log points received.')
                self._save(run)
                if value['status'] in {'completed', 'failed'}:
                    run['status'] = value['status']
                    return
                await asyncio.sleep(.5)
        finally:
            monitor.close()

    async def close(self):
        async with self.lock:
            if self.closed:
                return
            self.closed = True
            active = []
            for rid, task in self.tasks.items():
                if not task.done():
                    active.append(task)
                    already_stopping = self.live[rid].get('stop_requested')
                    self.live[rid]['stop_requested'] = True
                    if 'started_monotonic' in self.live[rid] and not already_stopping:
                        task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        os.close(self.lease)
        os.close(self.root_fd)


def _grade_output(case_id, workspace, name):
    """Parent-only semantic checks after child exit. Never executes model output."""
    from .mission_execution import _read
    body = _read(workspace, (name,), maximum=131072)
    text = body.decode('utf-8')
    if case_id == 'repair':
        expected = 'def shipping(total):\n    return 0 if total >= 50 else 5\n'
        try:
            passed = ast.dump(ast.parse(text)) == ast.dump(ast.parse(expected))
        except (SyntaxError, ValueError, RecursionError):
            passed = False
        checks = [{'name': 'exact boundary repair preserves other behavior', 'passed': passed}]
    elif case_id == 'csv':
        def pairs(items):
            value = {}
            for key, item in items:
                if key in value:
                    raise ValueError('Duplicate output fields')
                value[key] = item
            return value
        try:
            value = json.loads(text, object_pairs_hook=pairs)
        except ValueError:
            value = None
        checks = [{'name': 'exact decimal totals and excluded rows', 'passed': isinstance(value, dict)
            and type(value.get('rows')) is int and type(value.get('excluded')) is int and value == {
                'totals': {'North, Central': '12.30', 'South': '20.00'}, 'rows': 4, 'excluded': 1}}]
    else:
        from html.parser import HTMLParser

        class Report(HTMLParser):
            allowed_tags = frozenset(('html head title meta style body h1 h2 h3 h4 h5 h6 '
                'table thead tbody tfoot tr td th caption col colgroup p div span section '
                'article main header footer ul ol li strong em small br hr code pre a img '
                'figure figcaption b i u dl dt dd blockquote').split())

            def __init__(self):
                super().__init__()
                self.headings, self.paragraphs, self.tables = [], [], []
                self.table = self.row = self.cell = self.paragraph = None
                self.in_h1 = self.in_style = False
                self.language = self.external = self.invalid_table = False

            @staticmethod
            def normalize(parts):
                return ' '.join(''.join(parts).split())

            @staticmethod
            def unsafe_css(value):
                # A deliberately small report profile: no URLs, imports or escaped
                # CSS identifiers that could hide a resource-bearing declaration.
                return unsafe_report_css(value)

            def handle_starttag(self, tag, attrs):
                # Browsers can retain the first duplicate; dict() retains the last.
                # Do not let conversion erase contradictory resource attributes.
                self.external |= len(attrs) != len({key for key, _ in attrs})
                attrs = dict(attrs)
                self.in_h1 = self.in_h1 or tag == 'h1'
                self.in_style = self.in_style or tag == 'style'
                self.language |= tag == 'html' and attrs.get('lang') == 'en'
                self.external |= tag not in self.allowed_tags or any(
                    k.startswith('on') or k == 'http-equiv'
                    or k in {'src', 'href'} and v and not re.fullmatch(r'#[^\s,]*', v)
                    or k in {'srcset', 'ping', 'xlink:href', 'action', 'formaction',
                             'poster', 'background'} and bool(v)
                    for k, v in attrs.items())
                self.external |= self.unsafe_css(attrs.get('style', ''))
                if tag == 'table':
                    if self.table is not None:
                        self.invalid_table = True
                    self.table = []
                elif tag == 'tr':
                    if self.table is None or self.row is not None:
                        self.invalid_table = True
                    self.row = []
                elif tag in {'td', 'th'}:
                    if self.row is None or self.cell is not None:
                        self.invalid_table = True
                    self.cell = (tag, [])
                elif tag == 'p':
                    self.paragraph = []

            def handle_endtag(self, tag):
                if tag == 'h1':
                    self.in_h1 = False
                elif tag == 'style':
                    self.in_style = False
                elif tag in {'td', 'th'}:
                    if self.row is None or self.cell is None or self.cell[0] != tag:
                        self.invalid_table = True
                    else:
                        self.row.append((tag, self.normalize(self.cell[1])))
                    self.cell = None
                elif tag == 'tr':
                    if self.table is None or self.row is None or self.cell is not None:
                        self.invalid_table = True
                    else:
                        self.table.append(self.row)
                    self.row = None
                elif tag == 'table':
                    if self.table is None or self.row is not None:
                        self.invalid_table = True
                    else:
                        self.tables.append(self.table)
                    self.table = None
                elif tag == 'p' and self.paragraph is not None:
                    self.paragraphs.append(self.normalize(self.paragraph))
                    self.paragraph = None

            def handle_data(self, data):
                if self.in_style:
                    self.external |= self.unsafe_css(data)
                if self.in_h1:
                    self.headings.append(data)
                if self.cell is not None:
                    self.cell[1].append(data)
                if self.paragraph is not None:
                    self.paragraph.append(data)

            def metric_table(self):
                if self.invalid_table or self.table is not None:
                    return False
                expected = {'completed': '12', 'remaining': '3'}
                for rows in self.tables:
                    if not rows or len(rows[0]) != 2 or any(tag != 'th' or not value for tag, value in rows[0]):
                        continue
                    metrics = [tuple(value.casefold() for _, value in row) for row in rows[1:] if len(row) == 2]
                    if all([row for row in metrics if row[0] == label] == [(label, count)]
                           for label, count in expected.items()):
                        return True
                return False

        report = Report()
        report.feed(text)
        report.close()
        deadline = any(re.search(r'(?<![0-9])2026-11-15(?![0-9])', p) for p in report.paragraphs)
        checks = [
            {'name': 'project heading and English language', 'passed': report.language
             and bool(re.search(r'\bCedar\b', ' '.join(report.headings)))},
            {'name': 'metric table and deadline paragraph', 'passed': report.metric_table() and deadline},
            {'name': 'standalone nonexecutable HTML profile', 'passed': not report.external},
        ]

    artifact = {'id': case_id + '-output', 'name': name, 'bytes': len(body),
                'sha256': hashlib.sha256(body).hexdigest(), 'text': text[:8192], 'truncated': len(text) > 8192}
    return checks, artifact
