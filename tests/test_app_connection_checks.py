"""Verification owns only bounded initialize/list jobs and their cleanup."""
import asyncio
from types import SimpleNamespace

import pytest

from dream.bots.app_connections import ConnectionChecks


async def eventually(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(.01)


def fixture(*, hold=None, cleanup=None):
    captured, clients, current = [], [], {'revision': 'revision-1'}
    async def snapshot(name, revision):
        if revision != current['revision']:
            raise ValueError('Connection changed.')
        cfg = {'name': name, 'revision': revision, 'command': 'private-command'}
        captured.append(cfg)
        return cfg
    async def check(cfg):
        return cfg['revision'] == current['revision']
    class Client:
        def __init__(self):
            self.calls = []
            self.cleanup_pending = False
            self.stopped = False
            clients.append(self)
        async def start(self, configs):
            self.calls.append(configs)
            if hold:
                await hold.wait()
            # Accessing a tool's handler would fail this test. Discovery only.
            return [SimpleNamespace(name='private-tool', handler=None)], []
        async def stop(self):
            self.stopped = True
            self.cleanup_pending = cleanup is not None and not cleanup.is_set()
        async def wait_closed(self):
            if cleanup:
                await cleanup.wait()
            self.cleanup_pending = False
    checks = ConnectionChecks(snapshot=snapshot, current=check, client_factory=Client)
    return checks, clients, current


@pytest.mark.asyncio
async def test_initialization_and_listing_only_pass_after_close_and_hide_private_data():
    checks, clients, _ = fixture()
    job = await checks.start('fixture', 'revision-1')
    await eventually(lambda: checks.latest('fixture', 'revision-1').get('state') == 'passed')
    result = await checks.status(job['job_id'])
    assert result['tool_count'] == 1 and result['finished_at']
    assert len(clients) == 1 and clients[0].stopped and len(clients[0].calls) == 1
    assert 'private-' not in str(result)
    await checks.close()


@pytest.mark.asyncio
async def test_cancel_returns_promptly_but_final_ack_waits_for_actual_cleanup():
    hold, cleanup = asyncio.Event(), asyncio.Event()
    checks, clients, _ = fixture(hold=hold, cleanup=cleanup)
    job = await checks.start('fixture', 'revision-1')
    await eventually(lambda: bool(clients))
    result = checks.cancel(job['job_id'])
    assert result['state'] == 'cancelling' and result['finished_at'] is None
    await eventually(lambda: clients[0].stopped)
    assert (await checks.status(job['job_id']))['state'] == 'cancelling'
    cleanup.set()
    await eventually(lambda: checks.latest('fixture', 'revision-1').get('state') == 'cancelled')
    assert (await checks.status(job['job_id']))['finished_at']
    await checks.close()


@pytest.mark.asyncio
async def test_cancelled_but_retiring_jobs_hold_all_four_admission_slots():
    hold, cleanup = asyncio.Event(), asyncio.Event()
    checks, clients, _ = fixture(hold=hold, cleanup=cleanup)
    jobs = [await checks.start('fixture' + str(i), 'revision-1') for i in range(4)]
    await eventually(lambda: len(clients) == 4)
    for job in jobs:
        checks.cancel(job['job_id'])
    await eventually(lambda: all(client.stopped for client in clients))
    with pytest.raises(ValueError, match='Four'):
        await checks.start('fifth', 'revision-1')
    assert len(clients) == 4
    cleanup.set()
    await eventually(lambda: all(checks.latest('fixture'+str(i), 'revision-1').get('state') == 'cancelled' for i in range(4)))
    await checks.close()


@pytest.mark.asyncio
async def test_manual_source_change_marks_completed_check_stale():
    checks, _, current = fixture()
    job = await checks.start('fixture', 'revision-1')
    await eventually(lambda: checks.latest('fixture', 'revision-1').get('state') == 'passed')
    current['revision'] = 'revision-2'
    assert (await checks.status(job['job_id']))['state'] == 'stale'
    assert checks.latest('fixture', 'revision-2') is None
    await checks.close()


@pytest.mark.asyncio
async def test_invalidation_during_discovery_cannot_publish_success():
    hold = asyncio.Event()
    checks, clients, current = fixture(hold=hold)
    job = await checks.start('fixture', 'revision-1')
    await eventually(lambda: bool(clients))
    current['revision'] = 'revision-2'
    checks.invalidate({'fixture'})
    hold.set()
    await eventually(lambda: clients[0].stopped)
    assert (await checks.status(job['job_id']))['state'] == 'stale'
    assert checks.latest('fixture', 'revision-2') is None
    await checks.close()


@pytest.mark.asyncio
async def test_cancellation_before_worker_starts_finishes_without_spawning_client():
    checks, clients, _ = fixture()
    job = await checks.start('fixture', 'revision-1')
    checks.cancel(job['job_id'])
    await eventually(lambda: checks.latest('fixture', 'revision-1').get('state') == 'cancelled')
    assert (await checks.status(job['job_id']))['finished_at'] and not clients
    await checks.close()


@pytest.mark.asyncio
async def test_bounded_host_close_retains_cleanup_pending_checks_until_they_exit():
    hold, cleanup = asyncio.Event(), asyncio.Event()
    checks, clients, _ = fixture(hold=hold, cleanup=cleanup)
    job = await checks.start('fixture', 'revision-1')
    await eventually(lambda: bool(clients))
    assert await checks.close(timeout=.03) == 1
    assert (await checks.status(job['job_id']))['state'] == 'cancelling'
    with pytest.raises(ValueError, match='shutting down'):
        await checks.start('second', 'revision-1')
    cleanup.set()
    await eventually(lambda: checks.latest('fixture', 'revision-1').get('state') == 'cancelled')
    assert await checks.close() == 0


@pytest.mark.asyncio
async def test_failed_discovery_hides_remote_exception_and_retains_bounded_history():
    checks, clients, _ = fixture()
    class Broken:
        cleanup_pending = False
        async def start(self, configs):
            raise ValueError('PRIVATE token=https://secret.invalid/?credential=hidden')
        async def stop(self):
            pass
    checks._client = Broken
    first = None
    for number in range(33):
        job = await checks.start('fixture' + str(number), 'revision-1')
        first = first or job['job_id']
        await eventually(lambda: checks.latest('fixture' + str(number), 'revision-1')['state'] == 'failed')
        public = str(await checks.status(job['job_id']))
        assert not any(secret in public for secret in ('PRIVATE', 'secret.invalid', 'hidden'))
    with pytest.raises(ValueError, match='no longer exists'):
        await checks.status(first)
    assert len(checks._jobs) == 32
    await checks.close()


@pytest.mark.asyncio
async def test_duplicate_active_check_has_one_client_and_repeated_cancel_preserves_cleanup():
    hold, cleanup = asyncio.Event(), asyncio.Event()
    checks, clients, _ = fixture(hold=hold, cleanup=cleanup)
    job = await checks.start('fixture', 'revision-1')
    await eventually(lambda: bool(clients))
    assert (await checks.start('fixture', 'revision-1'))['job_id'] == job['job_id']
    for _ in range(5):
        checks.cancel(job['job_id'])
        await asyncio.sleep(.01)
        assert (await checks.status(job['job_id']))['state'] == 'cancelling'
    assert len(clients) == 1
    cleanup.set()
    await eventually(lambda: checks.latest('fixture', 'revision-1')['state'] == 'cancelled')
    await checks.close()


@pytest.mark.asyncio
async def test_polling_an_old_revision_does_not_invalidate_its_newer_check():
    checks, _, current = fixture()
    old = await checks.start('fixture', 'revision-1')
    await eventually(lambda: checks.latest('fixture', 'revision-1')['state'] == 'passed')
    current['revision'] = 'revision-2'
    await checks.start('fixture', 'revision-2')
    await eventually(lambda: checks.latest('fixture', 'revision-2')['state'] == 'passed')
    assert (await checks.status(old['job_id']))['state'] == 'stale'
    assert checks.latest('fixture', 'revision-2')['state'] == 'passed'
    await checks.close()
