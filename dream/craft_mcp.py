"""Standard-MCP stdio launcher for a qualified, isolated native Craft editor.

Usage: python -I -m dream.craft_mcp --app vectorcraft --workspace /chosen/project
Stdout belongs exclusively to the native MCP protocol. No GUI attachment or
host-execution fallback exists. The caller owns stdio/protocol/process limits.
Workspace alias admission is checked at startup. Dream's CraftApps wrapper also
checks before each call; standalone clients must keep a dedicated workspace fixed.
"""
from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import sys

from .craft_apps import get_app, installed_version, native_command, validate_workspace_tree, workspace_scope
from .core.execution import (
    ExecutionRefused, ExecutionScope, _bwrap_argv, _mount_descriptors,
    _socket_filter, _trusted_system_file, probe_sandbox,
)


def contained_argv(scope, executable, command, *, seccomp_fd, mount_fds):
    argv = _bwrap_argv(scope, executable, command, seccomp_fd=seccomp_fd, mount_fds=mount_fds)
    # The shared executor denies sockets. Craft also gets a private network
    # namespace and no network capabilities, even if shared defaults evolve.
    argv[1:1] = ['--unshare-net']
    at = argv.index('--cap-add')
    del argv[at:at + 2]
    return argv


async def launch(app_name: str, workspace: Path) -> None:
    app = get_app(app_name)
    scope = workspace_scope(workspace)
    if not _trusted_system_file(app.executable):
        raise ExecutionRefused('Craft requires the trusted system-installed CLI.')
    version = await installed_version(app)
    if version != app.version:
        raise ExecutionRefused(f'{app.name} requires qualified version {app.version}; installed version is {version or "unavailable"}.')
    capability = await probe_sandbox(ExecutionScope(scope.workspace, write_roots=()))
    if not capability.available:
        raise ExecutionRefused('Craft containment is unavailable. Native application was not launched.')
    await asyncio.to_thread(validate_workspace_tree, scope.workspace)
    with _socket_filter() as filter_fd, _mount_descriptors(scope) as mounts:
        argv = contained_argv(scope, capability.executable, native_command(app, scope.workspace),
                              seccomp_fd=filter_fd, mount_fds=mounts)
        for descriptor in (filter_fd, *mounts.values()):
            os.set_inheritable(descriptor, True)
        # Fixed environment: no bridge credentials, plugin paths, preload hooks,
        # displays, proxies, GPU selectors or owner application configuration.
        os.execve(argv[0], argv, {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8',
                                 'HOME': '/tmp/home', 'TMPDIR': '/tmp'})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app', required=True)
    parser.add_argument('--workspace', required=True, type=Path)
    args = parser.parse_args()
    try:
        asyncio.run(launch(args.app, args.workspace))
    except (ExecutionRefused, ValueError, OSError, TimeoutError) as exc:
        print(f'Craft launch refused: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
