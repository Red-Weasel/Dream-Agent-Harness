"""Optional writable mounts constrain mission commands without changing host Bash."""
import os
from pathlib import Path

import pytest

from dream.core.execution import (ExecutionRefused, ExecutionScope, _bwrap_argv,
                                   _mount_descriptors, probe_sandbox, run_contained)


def test_default_mount_stays_writable_and_narrow_scope_is_readonly(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    target = workspace / 'assigned.txt'
    target.write_text('original')
    scope = ExecutionScope(workspace)
    with _mount_descriptors(scope) as fds:
        args = _bwrap_argv(scope, '/usr/bin/bwrap', ['/bin/true'], seccomp_fd=123, mount_fds=fds)
        index = args.index(str(fds[workspace]))
        assert args[index-1] == '--bind-fd'
    scope = ExecutionScope(workspace, write_roots=(target,))
    with _mount_descriptors(scope) as fds:
        args = _bwrap_argv(scope, '/usr/bin/bwrap', ['/bin/true'], seccomp_fd=123, mount_fds=fds)
        index = args.index(str(fds[workspace]))
        assert args[index-1] == '--ro-bind-fd'
        index = args.index(str(fds[target]))
        assert args[index-1] == '--bind-fd'
        assert args[index+1] == str(target)


@pytest.mark.parametrize('kind', ['outside', 'symlink', 'ancestor_symlink', 'fifo', 'hardlink', 'missing', 'git'])
def test_unsafe_writable_mounts_refused(tmp_path, kind):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    target = workspace / 'assigned'
    if kind == 'outside':
        target = tmp_path / 'outside'
        target.write_text('private')
    elif kind in ('symlink', 'ancestor_symlink'):
        outside = tmp_path / 'outside'
        outside.mkdir()
        (outside / 'file').write_text('private')
        target.symlink_to(outside, target_is_directory=True)
        if kind == 'ancestor_symlink':
            target = target / 'file'
    elif kind == 'fifo':
        os.mkfifo(target)
    elif kind == 'hardlink':
        target.write_text('original')
        os.link(target, workspace / 'linked')
    elif kind == 'git':
        target = workspace / '.git'
        target.mkdir()
    with pytest.raises((ExecutionRefused, ValueError)):
        ExecutionScope(workspace, write_roots=(target,)).validate()


def test_mount_replacement_cannot_pin_outside(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    target = workspace / 'assigned.txt'
    target.write_text('original')
    outside = tmp_path / 'outside'
    outside.write_text('private')
    scope = ExecutionScope(workspace, write_roots=(target,))
    real_open = os.open

    def replaced(path, flags, *args, **kwargs):
        if Path(path) == target:
            target.unlink()
            target.symlink_to(outside)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, 'open', replaced)
    with pytest.raises((ExecutionRefused, OSError)):
        with _mount_descriptors(scope):
            pytest.fail('replacement must not enter the executor')


async def test_actual_contained_command_cannot_modify_unassigned_or_origin_file(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    assigned, other, origin = workspace / 'assigned', workspace / 'other', tmp_path / 'origin'
    assigned.write_text('before')
    other.write_text('preserve')
    origin.write_text('owner')
    scope = ExecutionScope(workspace, write_roots=(assigned,))
    capability = await probe_sandbox(scope)
    if not capability.available:
        pytest.skip('real contained fixture unavailable: ' + capability.reason)
    command = 'printf after > assigned; (printf bad > other) 2>/dev/null; (printf bad > "$1") 2>/dev/null; true'
    result = await run_contained(['/bin/bash', '--noprofile', '--norc', '-c', command, 'fixture', str(origin)],
                                 scope, timeout=5)
    assert result.returncode == 0
    assert assigned.read_text() == 'after'
    assert other.read_text() == 'preserve'
    assert origin.read_text() == 'owner'
