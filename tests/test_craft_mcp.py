"""Launcher contracts and opt-in actual, CPU-only OS containment/native checks."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from dream import craft_mcp
from dream.craft_apps import APPS
from dream.core.execution import ExecutionScope, _mount_descriptors, _socket_filter, probe_sandbox, run_owned


def test_argv_removes_network_capabilities_and_closes_host_surfaces(tmp_path, monkeypatch):
    from dream.core import execution
    monkeypatch.setattr(execution, '_trusted_runtime_directory', lambda path: True)
    scope = ExecutionScope(tmp_path)
    argv = craft_mcp.contained_argv(scope, '/usr/bin/bwrap', ['/usr/bin/vectorcraft-cli', 'mcp', '--headless'],
                                    seccomp_fd=10, mount_fds={tmp_path: 11})
    assert '--unshare-net' in argv and '--cap-add' not in argv
    assert '--seccomp' in argv and '--bind-fd' in argv
    assert '--dev-bind' not in argv and '--dev' in argv
    assert '/tmp/home' in argv
    assert str(Path.home()) not in argv
    assert not any('DISPLAY' in item or '/dev/dri' in item for item in argv)


@pytest.mark.asyncio
async def test_launcher_fails_closed_before_exec_on_untrusted_app(tmp_path, monkeypatch):
    monkeypatch.setattr(craft_mcp, '_trusted_system_file', lambda path: False)
    monkeypatch.setattr(os, 'execve', lambda *args: pytest.fail('must not exec'))
    with pytest.raises(RuntimeError, match='trusted'):
        await craft_mcp.launch('photocraft', tmp_path)


@pytest.mark.asyncio
async def test_launcher_fails_closed_when_containment_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(craft_mcp, '_trusted_system_file', lambda path: True)
    async def version(app):
        return app.version
    async def probe(scope):
        return type('Capability', (), {'available': False})()
    monkeypatch.setattr(craft_mcp, 'installed_version', version)
    monkeypatch.setattr(craft_mcp, 'probe_sandbox', probe)
    monkeypatch.setattr(os, 'execve', lambda *args: pytest.fail('must not exec'))
    with pytest.raises(RuntimeError, match='containment'):
        await craft_mcp.launch('photocraft', tmp_path)


@pytest.mark.asyncio
async def test_standalone_launcher_also_refuses_existing_hardlinks(tmp_path, monkeypatch):
    workspace = tmp_path / 'assets'
    workspace.mkdir()
    outside = tmp_path / 'outside'
    outside.write_text('unchanged')
    os.link(outside, workspace / 'alias')
    monkeypatch.setattr(craft_mcp, '_trusted_system_file', lambda path: True)

    async def version(app):
        return app.version

    async def probe(scope):
        return type('Capability', (), {'available': True, 'executable': '/usr/bin/bwrap'})()

    monkeypatch.setattr(craft_mcp, 'installed_version', version)
    monkeypatch.setattr(craft_mcp, 'probe_sandbox', probe)
    monkeypatch.setattr(os, 'execve', lambda *args: pytest.fail('must not exec'))
    with pytest.raises(ValueError, match='hard-linked'):
        await craft_mcp.launch('photocraft', workspace)
    assert outside.read_text() == 'unchanged'


@pytest.mark.asyncio
async def test_actual_cpu_boundary(tmp_path):
    scope = ExecutionScope(tmp_path / 'work')
    scope.workspace.mkdir()
    outside = tmp_path / 'outside.txt'
    outside.write_text('must stay private')
    (scope.workspace / 'escape').symlink_to(outside)
    capability = await probe_sandbox(scope)
    if not capability.available:
        pytest.skip('Host Linux containment unavailable: ' + capability.reason)
    script = '''import json, os, pathlib, socket
results = {}
for name, path in [('outside', os.environ['CHECK_OUTSIDE']), ('symlink', 'escape'),
                   ('gpu', '/dev/dri'), ('host_runtime', '/run/user')]:
    results[name] = pathlib.Path(path).exists()
try:
    socket.socket()
    results['network'] = True
except OSError:
    results['network'] = False
try:
    socket.socket(socket.AF_UNIX)
    results['unix_socket'] = True
except OSError:
    results['unix_socket'] = False
pathlib.Path('artifact.txt').write_text('contained output')
pathlib.Path(os.environ['HOME'], 'private.txt').write_text('temporary')
results['home'] = os.environ['HOME']
print(json.dumps(results))
'''
    with _socket_filter() as fd, _mount_descriptors(scope) as mounts:
        argv = craft_mcp.contained_argv(scope, capability.executable, ['/usr/bin/python3', '-I', '-c', script],
                                        seccomp_fd=fd, mount_fds=mounts)
        result = await run_owned(argv, cwd=scope.workspace, timeout=10, max_output=4096,
                                 env={'PATH': '/usr/bin:/bin', 'CHECK_OUTSIDE': str(outside)},
                                 pass_fds=(fd, *mounts.values()))
    assert result.returncode == 0, result.output.decode()
    observed = json.loads(result.output)
    assert observed == {'outside': False, 'symlink': False, 'gpu': False, 'host_runtime': False,
                        'network': False, 'unix_socket': False, 'home': '/tmp/home'}
    assert (scope.workspace / 'artifact.txt').read_text() == 'contained output'
    assert outside.read_text() == 'must stay private'
    assert not (scope.workspace / 'private.txt').exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('app', list(APPS))
async def test_native_handshake_when_explicitly_requested(app, tmp_path):
    if os.environ.get('DREAM_TEST_CRAFT_NATIVE') != '1':
        pytest.skip('Set DREAM_TEST_CRAFT_NATIVE=1 to exercise installed CPU-only native MCPs.')
    from dream.craft_apps import CraftApps
    service = CraftApps(tmp_path)
    try:
        tools = await service.discover(app)
        assert tools and all(tool['name'] and tool['input_schema'] for tool in tools)
    finally:
        await service.close()
