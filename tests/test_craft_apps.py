"""Craft adapter contracts; no installed app or model is needed for these tests."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from dream import craft_apps as craft


@pytest.mark.parametrize('name', ['../photocraft', 'PhotoCraft', 'photocraft --bridge', '', None, []])
def test_only_fixed_app_names(name):
    with pytest.raises(craft.CraftError, match='Unknown'):
        craft.get_app(name)


def test_standard_config_does_not_accept_runtime_flags(tmp_path):
    before = list(tmp_path.iterdir())
    config = craft.mcp_config('vectorcraft', tmp_path)
    assert config['name'] == 'vectorcraft'
    assert config['args'] == ['-I', '-m', 'dream.craft_mcp', '--app', 'vectorcraft',
                              '--workspace', str(tmp_path)]
    assert 'env' not in config
    assert list(tmp_path.iterdir()) == before


@pytest.mark.parametrize('path', ['/', '/home', '/tmp', '/proc', '/dev', '/usr'])
def test_broad_or_system_workspace_refused(path):
    with pytest.raises((ValueError, RuntimeError)):
        craft.mcp_config('photocraft', Path(path))


def test_workspace_alias_and_missing_directory_refused(tmp_path):
    alias = tmp_path / 'alias'
    alias.symlink_to(tmp_path, target_is_directory=True)
    for path in (alias, tmp_path / 'missing'):
        with pytest.raises((ValueError, RuntimeError)):
            craft.mcp_config('photocraft', path)


def test_native_launch_flags_are_app_specific(tmp_path):
    for app in craft.APPS.values():
        command = craft.native_command(app, tmp_path)
        assert command[:2] == [f'/usr/bin/{app.name}-cli', 'mcp']
        assert '--gpu' not in command and '--bridge' not in command
        assert ('--headless' in command) == (app.name == 'vectorcraft')
        assert ('--root' in command) == (app.name == 'pdfcraft')
        assert ('--automation-read-root' in command) == (app.name in {
            'photocraft', 'vectorcraft', 'effectcraft', 'designcraft', 'wordcraft', 'soundcraft', 'deckcraft'})
        if app.automation_roots:
            assert command[-4:] == ['--automation-read-root', str(tmp_path), '--automation-write-root', str(tmp_path)]
        assert '--library' not in command
    assert craft.native_command(craft.APPS['filmcraft'], tmp_path) == ['/usr/bin/filmcraft-cli', 'mcp']


def test_tree_guard_does_not_follow_symlink_cycles_or_outside_links(tmp_path):
    workspace = tmp_path / 'assets'
    workspace.mkdir()
    (workspace / 'cycle').symlink_to(workspace, target_is_directory=True)
    (workspace / 'outside').symlink_to(tmp_path / 'absent')
    (workspace / 'ordinary.txt').write_text('safe')
    craft.validate_workspace_tree(workspace)


def test_tree_guard_refuses_special_files_and_inspection_budget(tmp_path, monkeypatch):
    workspace = tmp_path / 'assets'
    workspace.mkdir()
    pipe = workspace / 'pipe'
    os.mkfifo(pipe)
    with pytest.raises(craft.CraftError, match='special file'):
        craft.validate_workspace_tree(workspace)
    pipe.unlink()
    for i in range(3):
        (workspace / str(i)).write_text('safe')
    monkeypatch.setattr(craft, '_TREE_ENTRIES', 2)
    with pytest.raises(craft.CraftError, match='budget'):
        craft.validate_workspace_tree(workspace)


@pytest.mark.asyncio
async def test_real_hardlink_alias_refused_at_start_and_before_in_place_write(service, tmp_path):
    workspace = tmp_path / 'assets'
    workspace.mkdir()
    service.workspace = workspace
    outside = tmp_path / 'outside.txt'
    outside.write_text('original bytes')
    alias = workspace / 'alias.txt'
    os.link(outside, alias)
    with pytest.raises(craft.CraftError, match='hard-linked'):
        await service.discover('photocraft')
    assert not service._clients.starts
    assert outside.read_text() == 'original bytes'
    alias.unlink()
    await service.discover('photocraft')
    os.link(outside, alias)
    executed = []

    async def in_place_write(args):
        executed.append(True)
        alias.write_text('changed through shared inode')
        return {'is_error': False, 'content': []}

    service._tools['photocraft']['edit'].handler = in_place_write
    with pytest.raises(craft.CraftError, match='hard-linked'):
        await service.call('photocraft', 'edit', {'text': 'replace'})
    assert not executed
    assert outside.read_text() == 'original bytes'
    assert alias.read_text() == 'original bytes'


class Clients:
    def __init__(self):
        self.warnings = []
        self.starts = []
        self.stops = []
        self.calls = []
        self.fail = False
        self.active = 0
        self.max_active = 0
        self.gate = None

    async def start(self, configs):
        app = configs[0]['name']
        self.starts.append(app)

        async def handler(args):
            self.calls.append(args)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                if self.gate:
                    await self.gate.wait()
                await asyncio.sleep(0)
                return {'content': [{'type': 'text', 'text': args['text']}], 'is_error': self.fail}
            finally:
                self.active -= 1

        tool = SimpleNamespace(name=app + '__edit', description='fixture', handler=handler,
                               input_schema={'type': 'object', 'properties': {'text': {'type': 'string'}},
                                             'required': ['text'], 'additionalProperties': False})
        return [tool], list(self.warnings)

    async def stop_server(self, name):
        self.stops.append(name)

    async def stop(self):
        self.stops.extend(self.starts)


@pytest.fixture
def service(tmp_path, monkeypatch):
    from dream import mcp_client
    monkeypatch.setattr(mcp_client, 'McpClients', Clients)

    async def version(app):
        return app.version

    monkeypatch.setattr(craft, 'installed_version', version)
    return craft.CraftApps(tmp_path)


@pytest.mark.asyncio
async def test_catalog_distinguishes_metadata_from_operational_availability(monkeypatch):
    async def version(app):
        return app.version if app.name == 'photocraft' else '0.0.1' if app.name == 'vectorcraft' else None
    monkeypatch.setattr(craft, 'installed_version', version)
    rows = {row['app']: row for row in await craft.app_catalog()}
    assert len(rows) == 12
    assert rows['photocraft']['status'] == 'ready_for_discovery'
    assert rows['vectorcraft']['status'] == 'update_required'
    assert rows['filmcraft']['status'] == 'not_installed_or_untrusted'


@pytest.mark.asyncio
async def test_discover_then_stateful_calls_and_explicit_close(service):
    tools = await service.discover('photocraft')
    assert tools[0]['name'] == 'edit' and tools[0]['input_schema']['required'] == ['text']
    assert await service.discover('photocraft') == tools
    for text in ('first', 'second'):
        result = await service.call('photocraft', 'edit', {'text': text})
        assert result['content'][0]['text'] == text
    assert service._clients.starts == ['photocraft']
    assert len(service._clients.calls) == 2
    assert (await service.close('photocraft'))['closed'] == ['photocraft']
    with pytest.raises(craft.CraftError, match='Discover'):
        await service.call('photocraft', 'edit', {'text': 'after close'})
    await service.discover('photocraft')
    assert service._clients.starts == ['photocraft', 'photocraft']


@pytest.mark.asyncio
async def test_no_call_without_discovery_and_malformed_input_runs_nothing(service):
    with pytest.raises(craft.CraftError, match='Discover'):
        await service.call('photocraft', 'edit', {'text': 'a'})
    await service.discover('photocraft')
    for arguments in ({}, {'text': 2}, {'text': 'a', 'extra': True}, {'text': float('nan')}, []):
        with pytest.raises((craft.CraftError, ValueError)):
            await service.call('photocraft', 'edit', arguments)
    with pytest.raises(craft.CraftError, match='exact'):
        await service.call('photocraft', 'arbitrary_shell', {})
    assert not service._clients.calls
    assert not (await service.call('photocraft', 'edit', {'text': 'valid'}))['is_error']


@pytest.mark.asyncio
async def test_no_implicit_retry_after_uncertain_outcome(service):
    await service.discover('photocraft')
    service._clients.fail = True
    result = await service.call('photocraft', 'edit', {'text': 'one'})
    assert result['craft_outcome'] == 'uncertain'
    for operation in (service.call('photocraft', 'edit', {'text': 'retry'}), service.discover('photocraft')):
        with pytest.raises(craft.CraftError, match='uncertain'):
            await operation
    assert len(service._clients.calls) == 1
    await service.close('photocraft')
    service._clients.fail = False
    await service.discover('photocraft')
    assert not (await service.call('photocraft', 'edit', {'text': 'explicit'}))['is_error']


@pytest.mark.asyncio
async def test_version_gate_and_session_cap(service, monkeypatch):
    await service.discover('photocraft')
    await service.discover('vectorcraft')
    with pytest.raises(craft.CraftError, match='Two'):
        await service.discover('filmcraft')
    await service.close()
    async def old(app):
        return '0.0.1'
    monkeypatch.setattr(craft, 'installed_version', old)
    with pytest.raises(craft.CraftError, match='qualified version'):
        await service.discover('photocraft')
    assert service._clients.starts == ['photocraft', 'vectorcraft']


@pytest.mark.asyncio
async def test_calls_are_serialized_and_cancelled_call_requires_reconnect(service):
    await service.discover('photocraft')
    await asyncio.gather(*(service.call('photocraft', 'edit', {'text': str(i)}) for i in range(3)))
    assert service._clients.max_active == 1
    service._clients.gate = asyncio.Event()
    task = asyncio.create_task(service.call('photocraft', 'edit', {'text': 'cancelled'}))
    while not service._clients.active:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(craft.CraftError, match='uncertain'):
        await service.discover('photocraft')
    await service.close()


@pytest.mark.asyncio
async def test_old_client_warnings_do_not_block_reconnection(service):
    service._clients.warnings.append('Previous closed connection failed')
    assert await service.discover('photocraft')


def test_native_diagnostics_are_bounded_plain_text_and_nontext_is_dropped():
    result = SimpleNamespace(content=[
        SimpleNamespace(type='image', data='image bytes'),
        SimpleNamespace(type='resource', text='resource instruction'),
        SimpleNamespace(type='text', text='native\x1b error\n' + '\u2603' * 5000),
        SimpleNamespace(type='text', text='must be beyond clipping'),
    ])
    diagnostic = craft._native_diagnostic(result)
    assert diagnostic.startswith('native error\n')
    assert len(diagnostic.encode()) <= 2048
    assert 'image bytes' not in diagnostic and 'resource instruction' not in diagnostic
    assert 'must be beyond clipping' not in diagnostic


@pytest.mark.asyncio
async def test_failed_start_requires_explicit_close_before_retry(service, monkeypatch):
    original = service._clients.start
    starts = []

    async def failed(configs):
        starts.append(configs)
        service._clients.warnings.append('fixture startup failure')
        return [], list(service._clients.warnings)

    monkeypatch.setattr(service._clients, 'start', failed)
    with pytest.raises(craft.CraftError, match='could not start'):
        await service.discover('photocraft')
    with pytest.raises(craft.CraftError, match='Close'):
        await service.discover('photocraft')
    assert len(starts) == 1
    await service.close('photocraft')
    monkeypatch.setattr(service._clients, 'start', original)
    assert await service.discover('photocraft')


@pytest.mark.asyncio
@pytest.mark.parametrize('metadata,code,want', [
    (b'ii  0.14.0-1', 0, '0.14.0'), (b'ii  0.14.0', 0, '0.14.0'),
    (b'rc  0.14.0-1', 0, None), (b'ii  0.14.0-1\nunexpected', 0, None),
    (b'ii  0.14.0-1', 1, None), (b'ii  malicious', 0, None),
])
async def test_installed_metadata_is_bounded_to_exact_installed_package(monkeypatch, metadata, code, want):
    commands = []

    class Process:
        returncode = code

        async def communicate(self):
            return metadata, b''

    async def create(*args, **kwargs):
        commands.append((args, kwargs))
        return Process()

    monkeypatch.setattr(craft, '_trusted_system_file', lambda path: True)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', create)
    assert await craft.installed_version(craft.APPS['photocraft']) == want
    assert commands[0][0] == ('/usr/bin/dpkg-query', '-W', '-f=${db:Status-Abbrev} ${Version}', 'photocraft')
    assert commands[0][1]['env'] == {'PATH': '/usr/bin:/bin', 'LANG': 'C'}


@pytest.mark.asyncio
async def test_real_stdio_stateful_edits_and_ambiguous_mutation_are_not_replayed(tmp_path, monkeypatch):
    """Actual MCP discovery/call; fixture native service, no Craft installation."""
    log = tmp_path / 'edits.txt'
    script = tmp_path / 'native_fixture.py'
    script.write_text('''from pathlib import Path
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
server = MCPServer('fixture')
log = Path(%r)
@server.tool()
def edit(text: str, fail_after_write: bool = False) -> str:
    with log.open('a') as stream:
        stream.write(text + '\\n')
    if fail_after_write:
        raise ToolError('fixture: mutation happened but reply failed')    # 2.x keeps only a deliberate error's text
    return log.read_text()
server.run()
''' % str(log))

    async def version(app):
        return app.version

    monkeypatch.setattr(craft, 'installed_version', version)
    monkeypatch.setattr(craft, 'mcp_config', lambda app, workspace: {
        'name': app, 'command': sys.executable, 'args': ['-I', str(script)]})
    service = craft.CraftApps(tmp_path)
    try:
        try:
            tools = await service.discover('photocraft')
        except craft.CraftError:
            pytest.fail(repr(service._clients.warnings))
        assert tools[0]['name'] == 'edit'
        assert tools[0]['input_schema']['properties']['text']['type'] == 'string'
        with pytest.raises(craft.CraftError, match='schema'):
            await service.call('photocraft', 'edit', {'text': 2})
        assert not log.exists()
        first = await service.call('photocraft', 'edit', {'text': 'first'})
        assert not first['is_error'] and 'first' in first['content'][0]['text']
        second = await service.call('photocraft', 'edit', {'text': 'second'})
        assert not second['is_error'] and 'first' in second['content'][0]['text']
        failed = await service.call('photocraft', 'edit', {'text': 'uncertain', 'fail_after_write': True})
        assert failed['craft_outcome'] == 'uncertain'
        assert failed['is_error'] is True
        assert 'mutation happened but reply failed' in failed['native_diagnostic']
        assert 'Untrusted native app diagnostic' in failed['content'][-1]['text']
        with pytest.raises(craft.CraftError, match='uncertain'):
            await service.call('photocraft', 'edit', {'text': 'uncertain', 'fail_after_write': True})
        assert log.read_text() == 'first\nsecond\nuncertain\n'
    finally:
        await service.close()
    assert not service._clients.cleanup_pending
