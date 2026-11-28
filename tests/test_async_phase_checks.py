"""Async acceptance retains host authority, cancellation and checked phase evidence."""
import asyncio

import pytest

from dream.core.phase_runner import PhaseSpec
from dream.core.recovery_runtime import RecoveryPending
from dream.core.run_state import RunState, digest
from dream.core.task_checkpoints import ManagedTaskCoordinator
from dream.memory.store import MemoryStore
from dream.memory.tasks import TaskStore
from test_managed_loop import worker as managed_worker
from test_phase_runner import configured


@pytest.fixture
def coordinator(tmp_path):
    store = MemoryStore(tmp_path / 'tasks.sqlite')
    journal = RunState(tmp_path / 'runs')
    contract = '- checked result'
    (journal.path / 'contract.md').write_text(contract)
    journal.record('created', goal='Create result', contract=contract,
                   contract_sha256=digest(contract), worker_workspace=str(tmp_path),
                   status='running', uncertain=False)
    key = object()
    c = ManagedTaskCoordinator(journal, TaskStore(store), recovery_check_authority=key)
    c.attach(standing_rules='Retain scope')
    yield c, key
    journal.close()
    store.close()


async def test_actual_awaited_check_records_observation_without_completing_task(coordinator):
    c, key = coordinator
    calls = []

    async def check():
        await asyncio.sleep(0)
        calls.append('executed')
        return True

    spec = PhaseSpec('phase', 'Create result', '- checked result', 'async-result', 'a'*64, check)
    assert await c.execute_check_async(spec.check_name, spec.check, authority=key) is True
    assert calls == ['executed']
    assert c.task['status'] != 'done'
    assert not c.boundary_eligibility()['eligible']
    assert 'recovery_check_executed' in (c.journal.path / 'ledger.jsonl').read_text()


async def test_wrong_authority_and_sync_callback_do_not_execute(coordinator):
    c, key = coordinator
    calls = []

    async def check():
        calls.append('executed')
        return True

    with pytest.raises(PermissionError):
        await c.execute_check_async('check', check, authority=object())
    with pytest.raises(ValueError):
        await c.execute_check_async('check', lambda: calls.append('bad'), authority=key)
    assert calls == []


async def test_cancelled_check_does_not_invent_a_finished_observation(coordinator):
    c, key = coordinator
    entered = asyncio.Event()
    cleaned = []

    async def check():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.append(True)

    before = c.journal.seq
    task = asyncio.create_task(c.execute_check_async('check', check, authority=key))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleaned == [True]
    assert c.journal.seq == before
    assert c.task['status'] != 'done'


async def test_invalid_result_and_exception_cannot_be_success(coordinator):
    c, key = coordinator

    async def invalid():
        return 'PASS'

    async def failed():
        raise RuntimeError('fixture check failed')

    with pytest.raises(ValueError, match='boolean'):
        await c.execute_check_async('check', invalid, authority=key)
    with pytest.raises(RuntimeError, match='fixture check failed'):
        await c.execute_check_async('check', failed, authority=key)
    body = (c.journal.path / 'ledger.jsonl').read_text()
    assert '"passed":false' in body.replace(' ', '')
    assert c.task['status'] != 'done'


async def test_concurrent_check_admission_refused(coordinator):
    c, key = coordinator
    entered, release = asyncio.Event(), asyncio.Event()

    async def check():
        entered.set()
        await release.wait()
        return True

    task = asyncio.create_task(c.execute_check_async('check', check, authority=key))
    await entered.wait()
    try:
        with pytest.raises(RecoveryPending):
            await c.execute_check_async('other', check, authority=key)
    finally:
        release.set()
        await task


@pytest.fixture
def phase_engine(tmp_path, monkeypatch):
    fixture = managed_worker.__wrapped__(tmp_path, monkeypatch)
    engine = next(fixture)
    yield engine
    try:
        next(fixture)
    except StopIteration:
        pass


async def test_phase_runner_records_actual_awaited_acceptance(phase_engine, tmp_path):
    from dream.core.phase_runner import PhaseRunner
    from dream.core.run_state import inspect_run

    reviewer = configured(phase_engine, tmp_path)
    observed = []

    async def check():
        await asyncio.sleep(0)
        observed.append((tmp_path / 'artifact.txt').read_text())
        return observed[-1] == 'generic phase 1'

    runner = PhaseRunner(phase_engine, [PhaseSpec('phase-1', 'generic phase 1',
        '- actual async result', 'awaited', 'a'*64, check)], goal='Full goal',
        state_dir=tmp_path / 'schedules', evaluator_backend_factory=reviewer)
    result = await runner.run()
    assert result.status == 'done'
    assert observed == ['generic phase 1']
    state = runner.inspect(result.schedule_id)
    child = inspect_run(tmp_path / 'schedules' / 'children', state['phases'][0]['run_id'])['state']
    assert child['phase_check']['status'] == 'passed'
    assert child['managed']['completed_receipt']


async def test_phase_cancellation_retains_exact_unfinished_check(phase_engine, tmp_path):
    from dream.core.phase_runner import PhaseRunner
    from dream.core.run_state import inspect_run

    reviewer = configured(phase_engine, tmp_path)
    entered = asyncio.Event()

    async def check():
        entered.set()
        await asyncio.Event().wait()
        return True

    runner = PhaseRunner(phase_engine, [PhaseSpec('phase-1', 'generic phase 1',
        '- actual async result', 'awaited', 'a'*64, check)], goal='Full goal',
        state_dir=tmp_path / 'schedules', evaluator_backend_factory=reviewer)
    task = asyncio.create_task(runner.run())
    try:
        await asyncio.wait_for(entered.wait(), 5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    state = runner.inspect(runner._journal.run_id)
    child = inspect_run(tmp_path / 'schedules' / 'children', state['phases'][0]['run_id'])['state']
    assert child['phase_check']['status'] == 'started'
    assert child['phase_check']['id']
    assert not child['managed'].get('completed_receipt')
