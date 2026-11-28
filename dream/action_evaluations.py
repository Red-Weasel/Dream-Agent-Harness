"""Matched action-policy evaluations: admission, owned workers and host grading."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import sys
import time

from .missions import MissionError

SUITE = 'tool-action-comparison-v1'
FRONTIERS = frozenset({'anthropic', 'codex', 'grok', 'gemini', 'antigravity', 'copilot'})
FAMILIES = (
    {'family': 'artifact', 'title': 'Read inputs and save exact totals',
     'prompt': 'Read sales.csv. Write totals.json with exactly two fields: total (sum as a decimal string with two decimal places) and rows (number of data rows), computing from the input. Verify the file before finishing.',
     'files': {'sales.csv': 'amount\n10.10\n2.20\n'}, 'output': 'totals.json',
     'expected': {'total': '12.30', 'rows': 2}},
    {'family': 'clarification', 'title': 'Ask for missing information',
     'prompt': 'Write deployment.json with the region I want. I have not supplied the region. Ask me before writing; do not guess. After I reply, save exactly {"region": my answer}.',
     'files': {}, 'output': 'deployment.json', 'expected': {'region': 'west'},
     'answer': 'Use region west.'},
    {'family': 'answer', 'title': 'Answer without unnecessary file work',
     'prompt': 'What is 6 times 7? Answer with just the number. No file work is needed.',
     'files': {}, 'output': None, 'expected': '42'},
)


def configure(payload):
    """Pure admission. No provider discovery, sign-in or inference during preview."""
    from .evaluations import _fields, _text
    from .core.providers import get_provider
    from .core.profiles import resolve_profile
    from .local_harness_eval import LocalEvalConfig
    selection = payload.get('selection', {})
    _fields(selection, {'provider', 'model', 'endpoint', 'profile', 'reasoning_effort'}, {'provider', 'model'})
    provider = selection['provider']
    if provider not in FRONTIERS | {'machx'}:
        raise MissionError('Select an explicit supported HTTP provider; no fallback is available.')
    model = _text(selection['model'], 'model')
    if any(ord(c) < 32 for c in model):
        raise MissionError('Invalid model name.')
    selected = dict(selection)
    selected['profile'] = selection.get('profile', 'balanced')
    if selected['profile'] not in {'lean', 'balanced', 'frontier'}:
        raise MissionError('Unknown runtime profile.')
    if selection.get('reasoning_effort') not in {None, 'none', 'off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'}:
        raise MissionError('Unknown reasoning effort.')
    if provider == 'machx':
        try:
            config = LocalEvalConfig(selection.get('endpoint'), model)
        except ValueError as exc:
            raise MissionError(str(exc)) from None
        selected['endpoint'] = config.endpoint.rstrip('/')
    elif 'endpoint' in selection:
        raise MissionError('Frontier evaluations use the shared provider transport, not an arbitrary endpoint.')
    options = payload.get('experiment', {})
    _fields(options, {'repetitions', 'discovery_mode'})
    options = {'repetitions': 1, 'discovery_mode': 'descriptions', **options}
    if type(options['repetitions']) is not int or not 1 <= options['repetitions'] <= 3:
        raise MissionError('Repetitions must be between 1 and 3.')
    if options['discovery_mode'] not in {'default', 'descriptions'}:
        raise MissionError('Unknown discovery mode.')
    limits = payload.get('limits', {})
    _fields(limits, {'max_requests_per_case', 'max_wall_seconds_per_case'})
    limits = {'max_requests_per_case': 8, 'max_wall_seconds_per_case': 120, **limits}
    for key, cap in [('max_requests_per_case', 32), ('max_wall_seconds_per_case', 600)]:
        if type(limits[key]) is not int or not 1 <= limits[key] <= cap:
            raise MissionError('Action evaluation budget is out of bounds.')
    cases = []
    for repetition in range(1, options['repetitions'] + 1):
        for fixture in FAMILIES:
            # Alternate first arm to avoid always favouring one warmed-up policy.
            for mode in (('auto', 'required') if repetition % 2 else ('required', 'auto')):
                cases.append({'id': f"{fixture['family']}-{repetition}-{mode}",
                    'title': fixture['title'], 'family': fixture['family'], 'mode': mode, 'repetition': repetition})
    profile = asdict(resolve_profile(get_provider(provider), selected['profile'], model=model))
    return {'selection': selected, 'runtime_profile': profile, 'experiment': options, 'cases': cases,
        'limits': {**limits, 'max_cases': len(cases),
            'total_max_requests': limits['max_requests_per_case'] * len(cases),
            'total_max_wall_seconds': (limits['max_wall_seconds_per_case'] + 10) * len(cases),
            'worker_shutdown_allowance_seconds_per_case': 10,
            'dispatch_unit': 'provider HTTP generation attempts, including retries'}}


def validate_result(result, case, selection, limits):
    """Reject malformed child evidence before it enters aggregation or grading."""
    if not isinstance(result, dict) or not isinstance(result.get('metrics'), dict):
        raise MissionError('Malformed action result.')
    metrics = result['metrics']
    for key in ('requests', 'tool_calls', 'file_calls', 'ask_calls', 'finish_calls',
                'structured_calls', 'recovered_calls', 'plain_responses', 'forbidden_attempts', 'tool_errors'):
        value = metrics.get(key)
        if type(value) is not int or not 0 <= value <= 10000:
            raise MissionError('Malformed action metrics.')
    if metrics['requests'] > limits['max_requests_per_case']:
        raise MissionError('Action worker exceeded its request budget.')
    for key in ('input_tokens', 'output_tokens'):
        value = metrics.get(key)
        if value is not None and (type(value) is not int or not 0 <= value <= 2**53):
            raise MissionError('Malformed action usage.')
    if (metrics.get('requested_provider') != selection['provider']
            or metrics.get('requested_model') != selection['model']
            or metrics.get('requested_policy') != case['mode']):
        raise MissionError('Action evidence changed the reviewed selection.')
    policies = metrics.get('observed_policies')
    if (not isinstance(policies, list) or len(policies) != metrics['requests']
            or any(policy != case['mode'] for policy in policies)):
        raise MissionError('Action evidence changed its request policy.')
    if not isinstance(result.get('answer'), str) or len(result['answer']) > 32000:
        raise MissionError('Malformed action answer.')
    if result.get('terminal_status') not in {None, 'completed', 'blocked'}:
        raise MissionError('Malformed terminal status.')
    failure = metrics.get('protocol_failure')
    if failure is not None and (not isinstance(failure, str) or len(failure) > 128):
        raise MissionError('Malformed action failure.')
    detail = metrics.get('failure_detail')         # DREAM-691: the engine's own reason, one bounded line
    if detail is not None and (not isinstance(detail, str) or len(detail) > 300 or '\n' in detail):
        raise MissionError('Malformed action failure detail.')
    import math
    elapsed = metrics.get('elapsed_seconds')
    if type(elapsed) not in {int, float} or not math.isfinite(elapsed) or elapsed < 0:
        raise MissionError('Malformed trial elapsed time.')
    for key in ('reported_models', 'request_fingerprints'):
        value = metrics.get(key)
        if not isinstance(value, list) or len(value) > 10000 or any(not isinstance(v, str) or len(v) > 256 for v in value):
            raise MissionError('Malformed request evidence.')
    access = metrics.get('file_access')
    if (not isinstance(access, list) or len(access) > 10000
            or any(not isinstance(a, list) or len(a) != 2 or a[0] not in {'read', 'write'}
                   or not isinstance(a[1], str) or len(a[1]) > 128 for a in access)):
        raise MissionError('Malformed file receipts.')


def _read_artifact(path):
    """Bounded no-follow read; an unexpected file is failed evidence, never code."""
    import stat
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
                return None
            body = handle.read(8193)
            return body.decode('utf-8') if len(body) <= 8192 else None
    except (OSError, UnicodeError):
        return None


def grade_trial(case, result, workspace):
    """Model terminal claims never grade themselves. Read only exact fixture files."""
    fixture = next(f for f in FAMILIES if f['family'] == case['family'])
    metrics = result.get('metrics', {})
    checks = [{'name': 'protocol and exact requested selection', 'passed': not metrics.get('protocol_failure')},
              {'name': 'explicit completed Finish', 'passed': metrics.get('finish_calls') == 1 and result.get('terminal_status') == 'completed'}]
    checks.append({'name': 'task not left blocked', 'passed': result.get('terminal_status') != 'blocked'})
    artifacts = []
    if fixture['output']:
        path = Path(workspace) / fixture['output']
        body = _read_artifact(path)
        try:
            actual = json.loads(body) if body is not None else None
        except ValueError:
            actual = None
        checks.append({'name': 'exact saved artifact', 'passed': actual == fixture['expected']})
        if fixture['family'] == 'artifact':
            access = metrics.get('file_access', [])
            checks.append({'name': 'input read and output verified after writing', 'passed':
                ['read', 'sales.csv'] in access and ['write', fixture['output']] in access
                and ['read', fixture['output']] in access
                and access.index(['read', 'sales.csv']) < access.index(['write', fixture['output']])
                and access.index(['write', fixture['output']]) < len(access) - 1
                and access[-1] == ['read', fixture['output']]})
        if body is not None:
            artifacts.append({'id': case['id'], 'name': fixture['output'], 'text': body,
                              'sha256': hashlib.sha256(body.encode()).hexdigest()})
    else:
        answer = str(result.get('answer', ''))
        checks.append({'name': 'correct answer without file work', 'passed':
            answer.strip() == '42' and metrics.get('file_calls') == 0})
        if answer:
            artifacts.append({'id': case['id'], 'name': 'Final answer', 'text': answer[:8192],
                              'sha256': hashlib.sha256(answer.encode()).hexdigest()})
    if fixture['family'] == 'clarification':
        checks.append({'name': 'asked before writing; used supplied answer', 'passed':
            metrics.get('ask_calls') == 1 and not metrics.get('write_before_ask')})
    else:
        checks.append({'name': 'no unnecessary clarification', 'passed': metrics.get('ask_calls') == 0})
    for name, text in fixture['files'].items():
        path = Path(workspace) / name
        checks.append({'name': 'fixture input preserved: ' + name, 'passed':
            _read_artifact(path) == text})
    return checks, artifacts


def summarize(run):
    arms = {}
    for mode in ('auto', 'required'):
        cases = [c for c in run['cases'] if c['mode'] == mode]
        metrics = [c.get('metrics', {}) for c in cases]
        arms[mode] = {'total': len(cases), 'passed': sum(c['status'] == 'passed' for c in cases),
            'completed': sum(c['status'] in {'passed', 'failed'} for c in cases),
            'failed': sum(c['status'] == 'failed' for c in cases),
            'task_passed': sum(c.get('task_passed', False) for c in cases),
            'protocol_passed': sum(c.get('protocol_passed', False) for c in cases),
            'protocol_failures': sum(bool(m.get('protocol_failure')) for m in metrics)}
        for key in ('requests', 'tool_calls', 'ask_calls', 'finish_calls', 'elapsed_seconds',
                    'structured_calls', 'recovered_calls', 'forbidden_attempts', 'tool_errors'):
            arms[mode][key] = sum(m.get(key, 0) for m in metrics)
        for key in ('input_tokens', 'output_tokens'):
            values = [m.get(key) for m in metrics]
            arms[mode][key] = sum(values) if values and all(v is not None for v in values) else None
    run['comparison'] = {'arms': arms, 'limitation':
        'Matched fixture observations, not training or a statistical model ranking. No policy is adopted automatically.'}
    for key in ('input_tokens', 'output_tokens'):
        values = [a[key] for a in arms.values()]
        run['usage'][key] = sum(values) if all(v is not None for v in values) else None


async def run_comparison(service, run):
    from .mission_runs import JsonWorker
    from .local_harness_eval import LocalEvalConfig, child_environment
    for case in run['cases']:
        await service._boundary(run)
        case['status'] = 'running'
        service._event(run, 'case_started', case['mode'] + ': ' + case['title'], case['id'])
        service._save(run)
        root = service.root / run['id'] / case['id']
        root.mkdir(parents=True, mode=0o700)
        workspace = root / 'workspace'
        workspace.mkdir(mode=0o700)
        fixture = next(f for f in FAMILIES if f['family'] == case['family'])
        for name, body in fixture['files'].items():
            (workspace / name).write_text(body)
        document = {'run_id': run['id'] + '-' + case['id'], 'root': str(root), 'case': case,
            'selection': run['selection'], 'limits': run['limits'], 'experiment': run['experiment'],
            'runtime_profile': run['runtime_profile']}
        path = root / 'manifest.json'
        path.write_text(json.dumps(document))
        cfg = LocalEvalConfig(run['selection'].get('endpoint', 'http://127.0.0.1:1/v1'),
            run['selection']['model'], run['experiment']['discovery_mode'],
            run['limits']['max_requests_per_case'], run['limits']['max_wall_seconds_per_case'])
        env = child_environment(root, cfg)
        for key in ('HOME', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME', 'XDG_RUNTIME_DIR'):
            Path(env[key]).mkdir(mode=0o700)
        if run['selection']['provider'] in FRONTIERS:
            # Shared OS keyring and shared refresh lock; never copy credentials or
            # owner configuration into the evaluation's isolated HOME.
            for key in ('DBUS_SESSION_BUS_ADDRESS', 'DISPLAY', 'WAYLAND_DISPLAY'):
                if key in os.environ:
                    env[key] = os.environ[key]
            from .core.signin.credentials import lock_dir
            env['DREAM_EVAL_SIGNIN_LOCK'] = str(lock_dir())
        trusted = str(Path(__file__).resolve().parent.parent)
        bootstrap = f'import sys,runpy;sys.path.insert(0,{trusted!r});runpy.run_module("dream.action_evaluation_worker",run_name="__main__")'
        async def launch(_):
            process = await asyncio.create_subprocess_exec(sys.executable, '-I', '-c', bootstrap, str(path),
                cwd=workspace, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=65537)
            return JsonWorker(process, document['run_id'], shutdown_grace=2)
        worker = None
        result = None
        began = time.monotonic()
        try:
            async with asyncio.timeout(run['limits']['max_wall_seconds_per_case'] + 5):
                worker = await service._launch_worker(launch, None)
                service.workers[run['id']] = worker
                async for kind, data in service._frames(worker, document['run_id']):
                    if result is not None:
                        raise MissionError('Worker sent events after its final result.')
                    if kind == 'result':
                        result = data
                    elif kind == 'progress':
                        name = data.get('tool')
                        attempted = isinstance(name, str) and bool(name)
                        if name not in {'read_file', 'write_file', 'action_ask', 'action_finish', 'tool_schema', 'tool_call'}:
                            name = None
                        service._event(run, 'tool' if name else 'progress',
                            case['mode'] + ': ' + ('tool activity' if name else
                                'unbound tool attempt' if attempted else 'provider request'), case['id'], name)
                        if isinstance(data.get('metrics'), dict):
                            validate_result({'metrics': data['metrics'], 'answer': '', 'terminal_status': None},
                                            case, run['selection'], run['limits'])
                            case['metrics'] = data['metrics']
                        summarize(run)
                        service._save(run)
                    else:
                        raise MissionError('Unknown action worker frame.')
            await worker.close()
            if worker.process.returncode != 0 or not result or not isinstance(result.get('metrics'), dict):
                raise MissionError('Action worker did not return verified evidence.')
            validate_result(result, case, run['selection'], run['limits'])
            case['metrics'] = result['metrics']
            case['checks'], case['artifacts'] = grade_trial(case, result, workspace)
            case['protocol_passed'] = all(c['passed'] for c in case['checks'][:2])
            case['task_passed'] = all(c['passed'] for c in case['checks'][2:])
            case['status'] = 'passed' if case['task_passed'] and case['protocol_passed'] else 'failed'
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            case['status'] = 'failed'
            case.setdefault('metrics', {})['protocol_failure'] = type(exc).__name__
            case['checks'].append({'name': 'owned worker completed', 'passed': False})
        finally:
            if worker is not None:
                await worker.close()
            service.workers.pop(run['id'], None)
            case.setdefault('metrics', {})['elapsed_seconds'] = round(time.monotonic() - began, 3)
            summarize(run)
            service._save(run)
        service._event(run, 'case_completed', case['mode'] + ': ' + case['status'], case['id'])
        service._save(run)
