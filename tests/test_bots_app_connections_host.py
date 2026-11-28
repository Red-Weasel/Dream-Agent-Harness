"""Connection actions remain responsive and retire affected owned sessions."""
import asyncio
from types import SimpleNamespace

import pytest

from dream.bots import apps
from test_bots_host import action, setup  # noqa: F401
from test_mcp_registry import isolated  # noqa: F401


async def test_check_cancel_and_status_bypass_unrelated_action_lock(setup):
    calls = []
    class Checks:
        async def start(self, name, revision):
            calls.append(('start', name, revision))
            return {'job_id': 'check', 'state': 'running'}
        async def status(self, key):
            calls.append(('status', key))
            return {'job_id': key, 'state': 'running'}
        def cancel(self, key):
            calls.append(('cancel', key))
            return {'job_id': key, 'state': 'cancelling'}
        async def close(self):
            return 0
    setup.host.connection_checks = Checks()
    async with setup.host._action_lock:
        async with asyncio.timeout(.3):
            await action(setup, None, 'server-verify-start', id='sample', expected_revision='v1')
            await action(setup, None, 'server-verify-status', job_id='check')
            result = await action(setup, None, 'server-verify-cancel', job_id='check')
    assert calls == [('start', 'sample', 'v1'), ('status', 'check'), ('cancel', 'check')]
    assert result['state'] == 'cancelling'


async def test_edit_keeps_omitted_target_and_retires_only_affected_sessions(setup, monkeypatch):
    calls = []
    async def edit(name, revision, patch, **kwargs):
        calls.append((name, revision, patch, kwargs))
        return {'affected': ['sample'], 'message': 'Saved'}
    monkeypatch.setattr(apps, 'edit_connection', edit)
    first, second = [setup.store.create(name, '', 'claude') for name in ('One', 'Two')]
    first.apps, second.apps = ['sample'], ['other']
    for bot in (first, second):
        setup.store.save_settings(bot)
    retired = []
    async def stop(names):
        retired.append(set(names))
    setup.host._proc(first).instance = SimpleNamespace(_mcp=SimpleNamespace(stop_servers=stop))
    setup.host._proc(second).instance = SimpleNamespace(_mcp=SimpleNamespace(stop_servers=lambda _: pytest.fail('unaffected session')))
    setup.host._apps_cache = {'old': True}
    await action(setup, None, 'server-edit', id='sample', expected_revision='v1', clear_credential=True)
    assert calls == [('sample', 'v1', {}, {'credential': None, 'clear_credential': True})]
    assert retired == [{'sample'}] and setup.host.procs[first.id].reload
    assert not setup.host.procs[second.id].reload and setup.host._apps_cache is None


async def test_connection_action_rejects_unknown_secret_fields_before_backend(setup, monkeypatch):
    async def add(*args, **kwargs):
        pytest.fail('unknown fields must not be silently discarded')
    monkeypatch.setattr(apps, 'add_connection', add)
    with pytest.raises(ValueError, match='fields'):
        await action(setup, None, 'server-add', name='sample', transport='http',
                     target='https://example.test/mcp', password='private')


def test_snapshot_exposes_matching_public_check_without_mutating_cached_rows(setup):
    record = {'job_id': 'check', 'state': 'running'}
    setup.host.connection_checks.latest = lambda name, revision: record if (name, revision) == ('sample', 'v1') else None
    setup.host._apps_cache = {'servers': [{'id': 'sample', 'revision': 'v1'}], 'plugins': [], 'skills': 0}
    assert setup.host.snapshot()['APPS']['servers'][0]['verification'] == record
    assert 'verification' not in setup.host._apps_cache['servers'][0]


async def test_host_create_verify_edit_delete_uses_real_revision_and_private_metadata(setup, isolated, monkeypatch):
    from dream.bots.app_connections import ConnectionChecks
    from dream.mcp_registry import snapshot_connection, check_current
    calls = []
    class Discovery:
        cleanup_pending = False
        async def start(self, configs):
            calls.append(configs)
            return [SimpleNamespace(handler=lambda _: pytest.fail('verification invoked a tool'))], []
        async def stop(self):
            pass
    setup.host._apps = apps.listing
    setup.host.connection_checks = ConnectionChecks(snapshot=snapshot_connection, current=check_current,
                                                   client_factory=Discovery, changed=setup.host._push)
    result = await action(setup, None, 'server-add', name='sample', transport='http', target='https://example.invalid/mcp?private=value')
    row = result['server']
    assert not row['on'] and 'private' not in str(setup.host.snapshot()['APPS'])
    job = await action(setup, None, 'server-verify-start', id='sample', expected_revision=row['revision'])
    from test_bots_host import eventually
    await eventually(lambda: setup.host.connection_checks.latest('sample', row['revision'])['state'] == 'passed')
    assert len(calls) == 1 and setup.host.snapshot()['APPS']['servers'][0]['verification']['tool_count'] == 1
    changed = await action(setup, None, 'server-edit', id='sample', expected_revision=row['revision'],
                           transport='http', target='https://example.invalid/replaced')
    assert (await action(setup, None, 'server-verify-status', job_id=job['job_id']))['state'] == 'stale'
    with pytest.raises(ValueError, match='changed'):
        await action(setup, None, 'server-delete', id='sample', expected_revision=row['revision'])
    await action(setup, None, 'server-delete', id='sample', expected_revision=changed['server']['revision'])
    assert setup.host.snapshot()['APPS']['servers'] == []


async def test_bound_origin_survives_extension_and_plugin_selection(isolated):
    import json
    from dream import config, extensions, plugins
    from dream.mcp_client import load_config
    from dream.mcp_registry import check_current
    isolated.write_text(json.dumps({'servers': [{'name': 'root', 'command': 'echo'}]}))
    root, _ = load_config(isolated)
    selected = extensions.filter_mcp_configs(root)
    assert await check_current(selected[0])
    path = config.PLUGINS_DIR / 'sample'
    path.mkdir(parents=True)
    (path / 'plugin.yaml').write_text('name: sample\ndescription: Test\nenabled: true\n')
    source = path / 'mcp.json'
    source.write_text(json.dumps({'servers': [{'name': 'child', 'command': 'echo'}]}))
    plugins.load()
    child = plugins.mcp_servers()[0]
    assert child['_dream_plugin'] == 'sample' and await check_current(child)
    source.unlink()
    assert not await check_current(child)


async def test_pending_retirement_is_reported_without_claiming_closed(setup, monkeypatch):
    async def delete(*args):
        return {'affected': ['sample'], 'removed': True}
    monkeypatch.setattr(apps, 'delete_connection', delete)
    bot = setup.store.create('One', '', 'claude')
    bot.apps = ['sample']
    setup.store.save_settings(bot)
    async def stop(names):
        pass
    setup.host._proc(bot).instance = SimpleNamespace(_mcp=SimpleNamespace(stop_servers=stop, cleanup_pending=True))
    result = await action(setup, None, 'server-delete', id='sample', expected_revision='v1')
    assert result['removed'] and 'cleanup_warning' in result


async def test_legacy_add_cancellation_cannot_publish_after_request_returns(setup, isolated, monkeypatch):
    import fcntl
    import os
    import threading
    from dream import mcp_registry
    lock = os.open(isolated.parent / '.bots-mcp.lock', os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    entered = threading.Event()
    original = mcp_registry.acquire_lock
    def acquire(*args, **kwargs):
        entered.set()
        return original(*args, **kwargs)
    monkeypatch.setattr(mcp_registry, 'acquire_lock', acquire)
    mutation = asyncio.create_task(action(setup, None, 'server-add', name='sample', command='echo fixture'))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        mutation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(mutation, 1)
        assert not isolated.exists()
    finally:
        os.close(lock)
        if not mutation.done():
            mutation.cancel()
            await asyncio.gather(mutation, return_exceptions=True)
    await asyncio.sleep(.04)
    assert not isolated.exists()
