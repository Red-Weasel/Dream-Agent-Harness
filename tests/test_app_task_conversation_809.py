"""DREAM-809: managed conversation identity and actual two-process MCP continuation."""
import json
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

from dream.tui.app import App
from dream.workspaces.registry import Registry, private_dir, project_identity


def test_task_scope_is_original_workspace_host_row_not_resume_source(tmp_path, monkeypatch):
    workspace, other = (tmp_path / 'checkout'), (tmp_path / 'other')
    workspace.mkdir()
    other.mkdir()
    root = private_dir(tmp_path / 'private-host')
    registry = Registry(root)
    for ident in ('one', 'two'):
        private_dir(root / 'sessions' / ident)
        path, device, inode, project = project_identity(workspace)
        registry.data['sessions'][ident] = {'workspace': path, 'device': device, 'inode': inode,
                                            'project_id': project, 'generation': 1}
    registry.save()
    monkeypatch.setenv('DREAM_WORKSPACE_HOST', '1')
    monkeypatch.setenv('DREAM_WORKSPACE_SESSION_ID', 'one')
    monkeypatch.setenv('DREAM_WORKSPACE_STATE_ROOT', str(root))
    monkeypatch.delenv('DREAM_DEEPSLEEP_NODE_ID', raising=False)
    lookup = App._managed_app_task_conversation
    app = SimpleNamespace(workspace=workspace, bot=None)
    directory, key = lookup(app)
    assert directory == root / 'app-task-tickets'
    assert re.fullmatch(r'[0-9a-f]{64}', key)
    registry.data['sessions']['one']['generation'] += 1
    registry.save()
    monkeypatch.setenv('DREAM_WORKSPACE_RECOVER_SESSION', 'an-old-provider-session')
    assert lookup(app) == (directory, key)
    assert lookup(SimpleNamespace(workspace=other, bot=None)) is None
    assert lookup(SimpleNamespace(workspace=workspace, bot=object())) is None
    monkeypatch.setenv('DREAM_WORKSPACE_SESSION_ID', 'two')
    assert lookup(app) != (directory, key)
    monkeypatch.setenv('DREAM_WORKSPACE_SESSION_ID', 'missing')
    assert lookup(app) is None
    monkeypatch.setenv('DREAM_WORKSPACE_STATE_ROOT', str(workspace))
    assert lookup(app) is None


def test_existing_remote_task_is_only_polled_in_new_process(tmp_path):
    # Both processes run the real MCP client/SDK against an in-process HTTP wire fixture. The fixture
    # is preloaded with the same remote task; only Dream's private ticket moves across processes.
    code = r'''
import asyncio, json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from test_app_asking_wired_793 import app, remote, started, REMOTE, said
from dream import mcp_tasks

async def run():
    mcp_tasks.INLINE_WAIT_S = 0.02
    first = len(sys.argv) == 3
    seen = []
    state = app.default_state(slow_looks=10000 if first else 0)
    clients = remote(state, seen=seen)
    clients.bind_task_conversation(Path(sys.argv[2]), 'original')
    try:
        tools = await started(clients, dict(REMOTE, headers={'Authorization': 'Bearer fixture'}))
        seen.clear()
        if first:
            result = await tools['docs__slow'].handler({})
        else:
            assert clients.has_saved_tasks
            inventory = said(await tools['app_continue'].handler({'id': 'list'}))
            assert sys.argv[3] in inventory and 'saved; not checked' in inventory
            assert not seen, 'inventory must never query app'
            result = await tools['app_continue'].handler({'id': sys.argv[3]})
        print(json.dumps([said(result), [m for m, _ in seen]]))
    finally:
        await clients.stop()

asyncio.run(run())
'''
    command = [sys.executable, '-c', code, str(Path(__file__).resolve().parent), str(tmp_path)]
    first, create = json.loads(subprocess.check_output(command, text=True, timeout=25))
    ticket = first.split()[2]
    assert re.fullmatch(r't[a-f0-9]{32}', ticket)
    assert create.count('tools/call') == 1
    second, recovery = json.loads(subprocess.check_output([*command, ticket], text=True, timeout=25))
    assert second == 'rendered'
    assert recovery == ['tasks/get']


@pytest.mark.asyncio
async def test_managed_engine_start_binds_original_job_store_before_connecting(tmp_path, monkeypatch):
    from dream import config, mcp_client, plugins, presets
    from dream.core import execution
    from dream.media import blender_live
    from dream.tools import context as tool_context
    from unittest.mock import AsyncMock

    # Booting the engine sets the process-wide tool context; restore it afterwards so later tests (the installed
    # skills of test_curated_skills.py) do not run under this engine's skill selection.
    monkeypatch.setattr(tool_context, '_CTX', tool_context._CTX)
    root, workspace = private_dir(tmp_path / 'host'), tmp_path / 'checkout'
    workspace.mkdir()
    private_dir(root / 'sessions' / 'row')
    registry = Registry(root)
    path, device, inode, project = project_identity(workspace)
    registry.data['sessions']['row'] = {'workspace': path, 'device': device, 'inode': inode,
                                        'project_id': project, 'generation': 2}
    registry.save()
    monkeypatch.setenv('DREAM_WORKSPACE_HOST', '1')
    monkeypatch.setenv('DREAM_WORKSPACE_SESSION_ID', 'row')
    monkeypatch.setenv('DREAM_WORKSPACE_STATE_ROOT', str(root))
    monkeypatch.setenv('DREAM_WORKSPACE_RECOVER_SESSION', 'old-session')
    monkeypatch.delenv('DREAM_DEEPSLEEP_NODE_ID', raising=False)
    app = object.__new__(App)
    app.provider, app.model, app.workspace, app.moe = 'openai', 'fixture', workspace, None
    engine = app._boot_engine()
    expected_root, key = app._managed_app_task_conversation()
    assert expected_root == root / 'app-task-tickets'
    monkeypatch.setattr(config, 'ensure_dirs', lambda: None)
    monkeypatch.setattr(config, 'SEMANTIC_MEMORY', False)
    monkeypatch.setattr(engine, '_open_memory', lambda *_: None)
    engine.tasks = None   # ordinarily created by _open_memory
    monkeypatch.setattr(execution, 'probe_sandbox', AsyncMock(return_value=None))
    monkeypatch.setattr(engine, '_local_helper_tool', AsyncMock(return_value=None))
    monkeypatch.setattr(plugins, 'load', lambda: ([], []))
    monkeypatch.setattr(plugins, 'mcp_servers', list)
    monkeypatch.setattr(blender_live, 'managed_servers', lambda _: ([], []))
    monkeypatch.setattr(mcp_client, 'load_config', lambda _: ([], []))
    monkeypatch.setattr(presets, 'start_session', lambda: ('Default', None))
    class ReachedConnections(Exception):
        pass
    async def reached(manager, configs):
        import hashlib
        assert configs == []
        assert manager.tasks._directory == expected_root / hashlib.sha256(key.encode()).hexdigest()
        raise ReachedConnections
    monkeypatch.setattr(mcp_client.McpClients, 'start', reached)
    monkeypatch.setattr(engine, '_cleanup', AsyncMock())
    with pytest.raises(ReachedConnections):
        await engine.start()
