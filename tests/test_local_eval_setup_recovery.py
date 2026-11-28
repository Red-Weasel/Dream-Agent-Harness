"""Private child setup faults expose useful static diagnostics and close resources."""
from dataclasses import asdict
import json
import subprocess
import sys

import pytest

from dream.local_harness_eval import LocalEvalConfig, child_environment


CHILD = r'''
import asyncio, contextlib, io, json, sys
from pathlib import Path
from types import SimpleNamespace
import httpx
from dream import local_harness_eval as local, local_eval_catalog, local_eval_skills, harness_eval
from dream.core import phase_runner
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.memory import store, tasks
mode = sys.argv[1]
secret = 'PRIVATE_SENTINEL /private/credential/path provider-response-secret'
events, clients, stores = [], [], []
original_client = httpx.AsyncClient
original_client_close = original_client.aclose
async def client_close(self):
    if mode in ('client_close', 'transport_close', 'preflight_cleanup', 'preflight_cancel',
                'all_close', 'all_close_cancel'):
        events.append('client_close')
    await original_client_close(self)
    if mode in ('client_close', 'preflight_cleanup', 'preflight_cancel', 'all_close', 'all_close_cancel'):
        raise OSError(secret)
original_client.aclose = client_close
def observed_client(*args, **kwargs):
    clients.append('fixture')
    return original_client(*args, **kwargs)
httpx.AsyncClient = observed_client
original_close = store.MemoryStore.close
class ObservedStore(store.MemoryStore):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        stores.append(self)
    def close(self):
        events.append('store_close')
        original_close(self)
        if mode in ('store_close', 'cancel_cleanup', 'primary_cleanup', 'run_cleanup',
                    'interrupt_cleanup', 'exit_cleanup'):
            raise OSError(secret)
store.MemoryStore = ObservedStore
original_background_close = OpenAICompatBackend.close_background
async def close_background(self):
    events.append('disconnect')
    await original_background_close(self)
    if mode == 'all_close':
        raise LookupError(secret)
    if mode == 'all_close_cancel':
        raise asyncio.CancelledError('primary-cancellation')
    if mode in ('disconnect', 'cancel_cleanup', 'primary_cleanup', 'run_cleanup',
                'interrupt_cleanup', 'exit_cleanup'):
        raise OSError(secret)
OpenAICompatBackend.close_background = close_background
if mode in ('all_close', 'all_close_cancel'):
    original_backend_init = OpenAICompatBackend.__init__
    class FaultProtocolTransport:
        async def aclose(self):
            events.append('protocol_transport_close')
            raise RuntimeError(secret)
    def backend_init(self, *args, **kwargs):
        original_backend_init(self, *args, **kwargs)
        self._transport = FaultProtocolTransport()
    OpenAICompatBackend.__init__ = backend_init
def fail(*args, **kwargs):
    raise ValueError(secret)
if mode == 'catalog':
    local_eval_catalog.build_tool_catalog = fail
if mode == 'skills':
    local_eval_skills.load_packaged_skills = fail
if mode == 'fixture_preparation':
    harness_eval.load_cases = fail
if mode == 'task_store':
    tasks.TaskStore.__init__ = fail
if mode == 'backend':
    OpenAICompatBackend.__init__ = fail
if mode in ('runner', 'primary_cleanup'):
    phase_runner.PhaseRunner.__init__ = fail
if mode == 'report':
    OpenAICompatBackend.discovery_report = fail
original_write = Path.write_text
def write(self, *args, **kwargs):
    if mode == 'snapshot' and self.name == 'catalog.json':
        raise PermissionError(secret)
    return original_write(self, *args, **kwargs)
Path.write_text = write
async def run(self):
    if mode == 'cancel_cleanup':
        raise asyncio.CancelledError('primary-cancellation')
    if mode == 'interrupt_cleanup':
        raise KeyboardInterrupt('primary-cancellation')
    if mode == 'exit_cleanup':
        raise SystemExit('primary-cancellation')
    if mode == 'run_cleanup':
        raise RuntimeError('Synthetic execution failed')
    return SimpleNamespace(status='done', schedule_id=None, message='')
phase_runner.PhaseRunner.run = run
def handler(request):
    if request.url.path == '/health' and mode == 'preflight_cleanup':
        raise ValueError('Synthetic preflight failure')
    if request.url.path == '/health' and mode == 'preflight_cancel':
        raise asyncio.CancelledError('primary-cancellation')
    responses = {
        '/health': {'status':'ok', 'inflight':0, 'queued':0, 'lanes_active':0},
        '/props': {'default_generation_settings':{'n_ctx':16384}, 'total_slots':1,
                   'slot_ctx':16384, 'prompt_cache_slots':1},
        '/v1/models': {'data':[{'id':'synthetic-fixture'}]},
    }
    assert request.method == 'GET' and request.url.path in responses
    return httpx.Response(200, json=responses[request.url.path])
def transport():
    if mode == 'transport_close':
        class FaultTransport(httpx.MockTransport):
            async def aclose(self):
                events.append('transport_close')
                await super().aclose()
                raise OSError(secret)
        return FaultTransport(handler)
    return httpx.MockTransport(handler)
original_fixture = local.run_fixture
async def fixture(config, root):
    if mode == 'unknown':
        raise ValueError(secret)
    if mode == 'isolation':
        local.Path.home = lambda: root / 'wrong-home'
    return await original_fixture(config, root, transport_factory=transport)
local.run_fixture = fixture
root = Path.cwd().parent
out, err = io.StringIO(), io.StringIO()
escaped = None
with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
    try:
        local.child_main()
    except SystemExit as exc:
        if exc.code == 'primary-cancellation':
            exit_code = None
            escaped = {'kind':type(exc).__name__, 'primary_preserved':True}
        else:
            exit_code = exc.code
    except BaseException as exc:
        exit_code = None
        escaped = {'kind':type(exc).__name__, 'primary_preserved':str(exc)=='primary-cancellation'}
closed = []
for instance in stores:
    try:
        instance._conn.execute('SELECT 1')
        closed.append(False)
    except Exception:
        closed.append(True)
    if not closed[-1]:
        original_close(instance)
report_path = root / 'report.json'
report = json.loads(report_path.read_text()) if report_path.exists() else None
print(json.dumps({'report':report, 'exit_code':exit_code, 'escaped':escaped,
                  'stdout':out.getvalue(), 'stderr':err.getvalue(),
                  'clients':clients, 'events':events, 'closed':closed}))
'''


def child(tmp_path, mode):
    config = LocalEvalConfig('http://127.0.0.1:9/v1', 'synthetic-fixture',
                            catalog_mode='builtin_tools_skills' if mode == 'skills' else 'builtin_tools',
                            max_wall_seconds=5)
    env = child_environment(tmp_path, config)
    for name in ('workspace', 'home', 'config', 'cache', 'data-home', 'runtime'):
        (tmp_path / name).mkdir(mode=0o700)
    result = subprocess.run([sys.executable, '-c', CHILD, mode], cwd=tmp_path / 'workspace', env=env,
                            input=json.dumps({'config':asdict(config), 'root':str(tmp_path)}),
                            text=True, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert 'PRIVATE_SENTINEL' not in result.stdout and '/private/credential' not in result.stdout
    assert 'provider-response-secret' not in result.stdout
    assert value['stdout'] == value['stderr'] == ''
    return value


@pytest.mark.parametrize('mode,stage', [
    ('isolation', 'isolation'), ('catalog', 'tool_catalog'), ('skills', 'packaged_skills'),
    ('backend', 'backend_setup'), ('runner', 'runner_setup'), ('snapshot', 'catalog_snapshot'),
    ('fixture_preparation', 'fixture_preparation'), ('task_store', 'task_store'), ('unknown', 'fixture'),
])
def test_setup_failure_reports_static_stage_without_secret_or_http(tmp_path, mode, stage):
    value = child(tmp_path, mode)
    assert value['exit_code'] == 1
    assert value['report']['passed'] is False
    assert value['report']['failure_stage'] == stage
    assert value['report']['failure_code']
    assert value['report']['failure_message']
    assert value['report']['live_endurance_qualified'] is False
    assert value['clients'] == []
    assert all(value['closed'])
    if mode not in ('isolation', 'fixture_preparation', 'unknown'):
        assert value['events'].count('store_close') == 1


@pytest.mark.parametrize('mode,stage', [('report', 'report'), ('disconnect', 'backend_cleanup'),
                                       ('store_close', 'store_cleanup')])
def test_reporting_or_cleanup_failure_cannot_advertise_success(tmp_path, mode, stage):
    value = child(tmp_path, mode)
    assert value['exit_code'] == 1
    assert value['report']['passed'] is False
    assert value['report']['failure_stage'] == stage
    assert value['closed'] == [True]
    assert value['events'] == ['disconnect', 'store_close']


def test_primary_setup_failure_survives_both_cleanup_failures(tmp_path):
    value = child(tmp_path, 'primary_cleanup')
    assert value['report']['status'] == 'ValueError'
    assert value['report']['failure_stage'] == 'runner_setup'
    assert value['events'] == ['disconnect', 'store_close']
    assert value['closed'] == [True]


@pytest.mark.parametrize('mode,kind', [('cancel_cleanup', 'CancelledError'),
                                      ('interrupt_cleanup', 'KeyboardInterrupt'),
                                      ('exit_cleanup', 'SystemExit')])
def test_cancellation_survives_both_cleanup_failures(tmp_path, mode, kind):
    value = child(tmp_path, mode)
    assert value['escaped'] == {'kind':kind, 'primary_preserved':True}
    assert value['report'] is None
    assert value['events'] == ['disconnect', 'store_close']
    assert value['closed'] == [True]


def test_failed_execution_keeps_its_original_failure_when_cleanup_also_fails(tmp_path):
    value = child(tmp_path, 'run_cleanup')
    assert value['exit_code'] == 1
    assert value['report']['status'] == 'RuntimeError'
    assert value['report']['failure_message'] == 'Synthetic execution failed'
    assert value['events'] == ['disconnect', 'store_close']
    assert value['closed'] == [True]


def test_successful_fixture_retains_report_contract_and_closes_in_order(tmp_path):
    value = child(tmp_path, 'success')
    assert value['exit_code'] == 0
    assert value['report']['passed'] is True
    assert value['report']['status'] == 'done'
    assert value['report']['fixture'] == 'data-totals'
    assert value['events'] == ['disconnect', 'store_close']
    assert value['closed'] == [True]


@pytest.mark.parametrize('mode', ['client_close', 'transport_close'])
def test_actual_client_or_transport_close_failure_cannot_report_success(tmp_path, mode):
    value = child(tmp_path, mode)
    assert value['exit_code'] == 1
    assert value['report']['status'] == 'OSError'
    assert value['report']['failure_stage'] == 'backend_cleanup'
    assert value['report']['passed'] is False
    assert value['events'][-1] == 'store_close'
    assert 'client_close' in value['events']
    if mode == 'transport_close':
        assert 'transport_close' in value['events']
    assert value['closed'] == [True]


@pytest.mark.parametrize('mode', ['preflight_cleanup', 'preflight_cancel'])
def test_preflight_primary_survives_actual_client_cleanup_failure(tmp_path, mode):
    value = child(tmp_path, mode)
    if mode == 'preflight_cancel':
        assert value['escaped'] == {'kind':'CancelledError', 'primary_preserved':True}
        assert value['report'] is None
    else:
        assert value['exit_code'] == 1
        assert value['report']['status'] == 'ValueError'
        assert value['report']['failure_message'] == 'Synthetic preflight failure'
    assert 'client_close' in value['events']
    assert value['events'][-1] == 'store_close'
    assert value['closed'] == [True]


def test_all_backend_cleanup_attempts_run_in_order_and_preserve_first_failure(tmp_path):
    value = child(tmp_path, 'all_close')
    assert value['exit_code'] == 1
    assert value['report']['status'] == 'LookupError'
    assert value['report']['failure_stage'] == 'backend_cleanup'
    assert value['report']['passed'] is False
    assert value['events'] == ['disconnect', 'protocol_transport_close', 'client_close', 'store_close']
    assert value['closed'] == [True]


def test_backend_cleanup_cancellation_still_closes_remaining_resources(tmp_path):
    value = child(tmp_path, 'all_close_cancel')
    assert value['escaped'] == {'kind':'CancelledError', 'primary_preserved':True}
    assert value['report'] is None
    assert value['events'] == ['disconnect', 'protocol_transport_close', 'client_close', 'store_close']
    assert value['closed'] == [True]
