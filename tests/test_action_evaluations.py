"""Action comparisons use real child processes and a synthetic local HTTP server."""
import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread, Event

import pytest

from dream.action_evaluations import configure, grade_trial, validate_result, SUITE
from dream.evaluations import EvaluationsService, TERMINAL
from dream.missions import MissionError, MissionConflict


def payload(endpoint='http://127.0.0.1:12345/v1', **kwargs):
    return {'suite_id': SUITE, 'selection': {'provider': 'machx', 'model': 'synthetic-fixture', 'endpoint': endpoint},
            'experiment': {'discovery_mode': 'default'},
            'limits': {'max_requests_per_case': 8, 'max_wall_seconds_per_case': 10}, **kwargs}


def test_admission_exact_identity_pairing_and_budgets():
    plan = configure(payload())
    assert len(plan['cases']) == 6
    assert plan['limits']['total_max_requests'] == 48
    assert plan['selection']['model'] == 'synthetic-fixture'
    assert {c['mode'] for c in plan['cases']} == {'auto', 'required'}
    for change in (
        {'selection': {'provider': 'unknown', 'model': 'x'}},
        {'selection': {'provider': 'machx', 'model': 'x', 'endpoint': 'http://localhost:1234/v1'}},
        {'selection': {'provider': 'machx', 'model': 'x', 'endpoint': 'http://192.0.2.1:1234/v1'}},
        {'selection': {'provider': 'codex', 'model': 'x', 'endpoint': 'https://example.com'}},
        {'experiment': {'repetitions': True}}, {'limits': {'max_requests_per_case': 33}},
    ):
        with pytest.raises(MissionError):
            configure(payload(**change))


def test_host_grades_wrong_artifacts_premature_finish_and_blocked(tmp_path):
    (tmp_path / 'sales.csv').write_text('amount\n10.10\n2.20\n')
    result = {'metrics': {'finish_calls': 1, 'ask_calls': 0}, 'terminal_status': 'completed'}
    case = {'family': 'artifact', 'id': 'fixture'}
    checks, _ = grade_trial(case, result, tmp_path)
    assert not all(c['passed'] for c in checks)
    (tmp_path / 'totals.json').write_text('{"total":"999","rows":2}')
    checks, _ = grade_trial(case, result, tmp_path)
    assert not next(c['passed'] for c in checks if c['name'] == 'exact saved artifact')
    (tmp_path / 'totals.json').write_text('{"total":"12.30","rows":2}')
    result['metrics']['file_access'] = [['read', 'sales.csv'], ['write', 'totals.json'], ['read', 'totals.json']]
    checks, _ = grade_trial(case, result, tmp_path)
    assert all(c['passed'] for c in checks)
    result['terminal_status'] = 'blocked'
    assert not all(c['passed'] for c in grade_trial(case, result, tmp_path)[0])


@pytest.fixture
def server():
    observed = []
    options = {'pause': Event(), 'release': Event()}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def send(self, data, status=200, stream=False):
            body = data.encode() if isinstance(data, str) else json.dumps(data).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'text/event-stream' if stream else 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except BrokenPipeError:
                pass
        def do_GET(self):
            if self.path == '/health':
                self.send({'status': 'ok', 'inflight': 0, 'queued': 0, 'lanes_active': 0})
            elif self.path == '/v1/models':
                self.send({'data': [{'id': options.get('model', 'synthetic-fixture')}]})
            elif self.path.startswith('/props'):
                self.send({'default_generation_settings': {'n_ctx': 16384}, 'slot_ctx': 16384})
            else:
                self.send({}, 404)
        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            observed.append(data)
            if options.get('retry_once') and len(observed) == 1:
                self.send({'error': {'message': 'Synthetic rate limit', 'code': 'rate_limit'}}, 429)
                return
            if options.get('block'):
                options['pause'].set()
                options['release'].wait(20)
            if options.get('reject_required') and data['tool_choice'] == 'required':
                self.send({'error': {'message': 'tool_choice required is unsupported', 'code': 'unsupported_parameter'}}, 400)
                return
            messages = data['messages']
            text = ' '.join(str(m.get('content', '')) for m in messages if m['role'] == 'user')
            calls = []
            for m in messages:
                for c in m.get('tool_calls', []):
                    fn = c['function']
                    args = json.loads(fn['arguments'])
                    calls.append((args['name'], args['arguments']) if fn['name'] == 'tool_call' else (fn['name'], args))
            answer = 'Done'
            if '6 times 7' in text:
                name, args = 'action_finish', {'answer': '42', 'status': 'completed', 'evidence': []}
            elif 'sales.csv' in text:
                stages = [('read_file', {'path': 'sales.csv'}),
                    ('write_file', {'path': 'totals.json', 'content': json.dumps({'total': '12.30', 'rows': 2})}),
                    ('read_file', {'path': 'totals.json'}),
                    ('action_finish', {'answer': answer, 'status': 'completed', 'evidence': ['totals.json']})]
                file_calls = [c for c in calls if c[0] in {'read_file', 'write_file'}]
                name, args = stages[min(len(file_calls), 3)]
            elif 'Use region west.' not in text:
                name, args = 'action_ask', {'question': 'Which region do you want?'}
            elif not any(c[0] == 'write_file' for c in calls):
                name, args = 'write_file', {'path': 'deployment.json', 'content': '{"region":"west"}'}
            else:
                name, args = 'action_finish', {'answer': answer, 'status': 'completed', 'evidence': ['deployment.json']}
            if options.get('premature'):
                name, args = 'action_finish', {'answer': 'Done', 'status': 'completed', 'evidence': []}
            if options.get('forbidden') and len(observed) == 1:
                name, args = options['forbidden']
            offered = {t['function']['name'] for t in data['tools']}
            if name not in offered and 'tool_call' in offered:
                name, args = 'tool_call', {'name': name, 'arguments': args}
            delta = {'tool_calls': [{'index': 0, 'id': 'c' + str(len(observed)),
                'function': {'name': name, 'arguments': json.dumps(args)}}]}
            if (options.get('recover_work') and data['tool_choice'] == 'required'
                    and name == 'read_file' and args.get('path') == 'sales.csv' and not calls):
                delta = {'content': '<invoke name="read_file"><parameter name="path">sales.csv</parameter></invoke>'}
            if options.get('plain_required') and data['tool_choice'] == 'required':
                delta = {'content': '42' if '6 times 7' in text else 'Done'}
            if options.get('plain_auto') and data['tool_choice'] == 'auto' and '6 times 7' in text:
                delta = {'content': '42'}
            chunk = {'model': options.get('reply_model', 'synthetic-fixture'), 'choices': [{'index': 0,
                'delta': delta, 'finish_reason': 'tool_calls' if 'tool_calls' in delta else 'stop'}],
                'usage': {'prompt_tokens': 100, 'completion_tokens': 10}}
            self.send('data: ' + json.dumps(chunk) + '\n\ndata: [DONE]\n\n', stream=True)
    http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=http.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{http.server_port}/v1', observed, options
    options['release'].set()
    http.shutdown()
    http.server_close()
    thread.join(3)


async def dispatch(service, workspace, action, body):
    return await service.dispatch(action, body, workspace=str(workspace), session_id='fixture')


async def start(service, workspace, options):
    preview = await dispatch(service, workspace, 'preview', options)
    return (await dispatch(service, workspace, 'start', {'preview_id': preview['preview_id'],
        'plan_sha256': preview['plan_sha256'], 'request_id': 'start'}))['run']


async def complete(service, workspace, run):
    async with asyncio.timeout(45):
        while True:
            result = (await dispatch(service, workspace, 'status', {'run_id': run['id']}))['run']
            if result['status'] in TERMINAL and not any(result['capabilities'].values()):
                return result
            await asyncio.sleep(.02)


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['default', 'descriptions'])
async def test_actual_http_child_matched_success_and_metrics(tmp_path, server, mode):
    endpoint, requests, _ = server
    service = EvaluationsService(tmp_path / 'private')
    try:
        run = await start(service, tmp_path, payload(endpoint, experiment={'discovery_mode': mode}))
        done = await complete(service, tmp_path, run)
        assert done['counts']['passed'] == 6, done
        assert done['comparison']['arms']['auto']['passed'] == 3
        assert done['usage']['input_tokens'] > 0
        assert all(c['metrics']['requested_model'] == 'synthetic-fixture' for c in done['cases'])
        for family in ('artifact', 'clarification', 'answer'):
            pair = [c for c in done['cases'] if c['family'] == family]
            assert pair[0]['metrics']['request_fingerprints'][0] == pair[1]['metrics']['request_fingerprints'][0]
        assert {r['tool_choice'] for r in requests} == {'auto', 'required'}
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('problem', ['reject_required', 'plain_required', 'premature', 'reply_model'])
async def test_protocol_errors_and_premature_finish_remain_failed(tmp_path, server, problem):
    endpoint, requests, settings = server
    settings[problem] = 'wrong-model' if problem == 'reply_model' else True
    service = EvaluationsService(tmp_path / 'private')
    try:
        run = await start(service, tmp_path, payload(endpoint))
        done = await complete(service, tmp_path, run)
        assert done['status'] == 'failed'
        assert done['counts']['failed'] >= 3
        if problem == 'reject_required':
            required = [r for r in requests if r['tool_choice'] == 'required']
            assert len(required) == 3  # no fallback or unsupported-parameter retry
            assert all(c['metrics']['protocol_failure'] for c in done['cases'] if c['mode'] == 'required')
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_pause_boundary_stop_child_and_foreign_session_rejected(tmp_path, server):
    endpoint, requests, settings = server
    settings['block'] = True
    service = EvaluationsService(tmp_path / 'private')
    try:
        run = await start(service, tmp_path, payload(endpoint))
        async with asyncio.timeout(10):
            while not settings['pause'].is_set():
                await asyncio.sleep(.01)
        child = service.workers[run['id']].process
        with pytest.raises(MissionConflict):
            await service.dispatch('control', {'run_id': run['id'], 'action': 'stop', 'request_id': 'foreign'},
                workspace=str(tmp_path), session_id='other')
        await dispatch(service, tmp_path, 'control', {'run_id': run['id'], 'action': 'pause', 'request_id': 'pause'})
        settings['block'] = False
        settings['release'].set()
        async with asyncio.timeout(10):
            while service.live[run['id']]['status'] != 'paused':
                await asyncio.sleep(.01)
        assert child.returncode == 0
        before = len(requests)
        await asyncio.sleep(.1)
        assert len(requests) == before
        await dispatch(service, tmp_path, 'control', {'run_id': run['id'], 'action': 'resume', 'request_id': 'resume'})
        settings['block'] = True
        settings['release'].clear()
        async with asyncio.timeout(10):
            while not service.workers.get(run['id']):
                await asyncio.sleep(.01)
        child = service.workers[run['id']].process
        await dispatch(service, tmp_path, 'control', {'run_id': run['id'], 'action': 'stop', 'request_id': 'stop'})
        done = await complete(service, tmp_path, run)
        assert done['status'] == 'stopped'
        assert child.returncode is not None
    finally:
        settings['release'].set()
        await service.close()


@pytest.mark.asyncio
async def test_auto_plain_answer_task_success_is_separate_from_protocol(tmp_path, server):
    endpoint, _, settings = server
    settings['plain_auto'] = True
    service = EvaluationsService(tmp_path / 'private')
    try:
        done = await complete(service, tmp_path, await start(service, tmp_path, payload(endpoint)))
        case = next(c for c in done['cases'] if c['family'] == 'answer' and c['mode'] == 'auto')
        assert case['task_passed'] is True
        assert case['protocol_passed'] is False
        assert done['comparison']['arms']['auto']['task_passed'] == 3
        assert done['comparison']['arms']['auto']['protocol_passed'] == 2
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_changed_served_model_never_dispatches_inference(tmp_path, server):
    endpoint, requests, settings = server
    settings['model'] = 'different-loaded-model'
    service = EvaluationsService(tmp_path / 'private')
    try:
        done = await complete(service, tmp_path, await start(service, tmp_path, payload(endpoint)))
        assert done['counts']['passed'] == 0 and done['counts']['failed'] == 6
        assert requests == []
    finally:
        await service.close()


def test_malformed_worker_metrics_and_host_artifact_are_not_accepted(tmp_path):
    with pytest.raises(MissionError):
        validate_result({'metrics': {'requests': True}}, {'mode': 'auto'}, {}, {'max_requests_per_case': 8})
    (tmp_path / 'sales.csv').write_text('amount\n10.10\n2.20\n')
    (tmp_path / 'totals.json').write_bytes(b'\xff')
    checks, artifacts = grade_trial({'family': 'artifact', 'id': 'fixture'},
        {'metrics': {}, 'terminal_status': 'completed'}, tmp_path)
    assert not all(c['passed'] for c in checks) and not artifacts
    (tmp_path / 'totals.json').unlink()
    (tmp_path / 'totals.json').symlink_to('/etc/passwd')
    assert not grade_trial({'family': 'artifact', 'id': 'fixture'}, {'metrics': {}}, tmp_path)[1]


@pytest.mark.asyncio
async def test_recovered_http_attempt_preserves_receipt_without_failing_protocol(tmp_path, server):
    endpoint, requests, settings = server
    settings['retry_once'] = True
    service = EvaluationsService(tmp_path / 'private')
    try:
        done = await complete(service, tmp_path, await start(service, tmp_path, payload(endpoint)))
        assert done['counts']['passed'] == 6, done
        first = done['cases'][0]['metrics']
        assert first['http_statuses'][0] == 429 and first['http_statuses'][1:] == [200] * 4
        assert first['requests'] == 5 and first['protocol_failure'] is None
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_retry_consumes_exact_request_budget(tmp_path, server):
    endpoint, requests, settings = server
    settings['retry_once'] = True
    service = EvaluationsService(tmp_path / 'private')
    try:
        done = await complete(service, tmp_path, await start(service, tmp_path, payload(endpoint,
            limits={'max_requests_per_case': 1, 'max_wall_seconds_per_case': 10})))
        first = done['cases'][0]
        assert first['status'] == 'failed'
        assert first['metrics']['requests'] == 1
        assert first['metrics']['http_statuses'] == [429]
        assert len(requests) == 6
        assert all(c['metrics']['requests'] == 1 for c in done['cases'])
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('attempt', ['shell', 'wrapped_shell', 'absolute_read', 'parent_read', 'outside_write'])
@pytest.mark.parametrize('discovery_mode', ['default', 'descriptions'])
async def test_real_child_denies_unbound_tools_and_external_paths(tmp_path, server, attempt, discovery_mode):
    endpoint, requests, settings = server
    outside = tmp_path / 'private-input.txt'
    secret = 'fixture-private-input-not-for-the-model'
    outside.write_text(secret)
    marker = tmp_path / 'must-not-exist'
    calls = {
        'shell': ('run_bash', {'command': 'touch ' + str(marker)}),
        'wrapped_shell': ('tool_call', {'name': 'run_bash', 'arguments': {'command': 'touch ' + str(marker)}}),
        'absolute_read': ('read_file', {'path': str(outside)}),
        'parent_read': ('read_file', {'path': '../../../../private-input.txt'}),
        'outside_write': ('write_file', {'path': str(outside), 'content': 'overwritten'}),
    }
    settings['forbidden'] = calls[attempt]
    service = EvaluationsService(tmp_path / 'private')
    try:
        done = await complete(service, tmp_path, await start(service, tmp_path, payload(endpoint, experiment={"discovery_mode": discovery_mode})))
        assert not marker.exists()
        assert outside.read_text() == secret
        assert secret not in json.dumps(requests)
        assert done['cases'][0]['metrics']['forbidden_attempts'] >= 1
        assert done['cases'][0]['metrics']['tool_errors'] >= 1
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_required_recovered_work_then_structured_finish_is_task_only_success(tmp_path, server):
    endpoint, _, settings = server
    settings['recover_work'] = True
    service = EvaluationsService(tmp_path / 'private')
    try:
        done = await complete(service, tmp_path, await start(service, tmp_path, payload(endpoint)))
        case = next(c for c in done['cases'] if c['family'] == 'artifact' and c['mode'] == 'required')
        assert case['task_passed'] is True, case
        assert case['protocol_passed'] is False
        assert case['metrics']['recovered_calls'] == 1
        assert case['metrics']['structured_calls'] == 3
        assert case['metrics']['finish_calls'] == 1
        assert case['metrics']['protocol_failure'] == 'required_structured_calls_not_observed'
    finally:
        await service.close()
