"""DREAM-819: a conversation is continued after the machine restarts.

The owner, 2026-12-01: after a restart every conversation from before it answered "Repository folder was replaced;
open a new conversation", for Continue and for Recover alike. A conversation's row recorded its folder's device
number beside the path and the inode, and all three had to match. The kernel numbers a disk when the machine starts:
his main drive was 66306 before and 66307 after (another drive 66308 and 66309), with every inode unchanged.

The workspace service itself, in this process, with a stand-in for the conversation process. No model."""
import hashlib
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from dream.workspaces.host import Host
from dream.workspaces.registry import project_identity, validate_project


def choice():
    return {'kind': 'provider', 'provider': 'anthropic', 'model': 'claude-opus-5-5', 'shared_signin': True}


def as_before_the_restart(row, device):
    """The row as an earlier start of the machine wrote it: that start's device number, and the project id of the
    time, which was made from the path, the device and the inode."""
    old = hashlib.sha256(f"{row['workspace']}\0{device}\0{row['inode']}".encode()).hexdigest()[:24]
    row.update(device=device, project_id=old)
    return old


@pytest.fixture
def service(tmp_path):
    project = tmp_path / 'project'
    project.mkdir()
    started = []
    gone = subprocess.Popen([sys.executable, '-c', 'pass'])
    gone.wait()

    def worker(command, workspace, env):
        started.append({'workspace': workspace, 'env': dict(env)})
        return SimpleNamespace(proc=SimpleNamespace(pid=gone.pid, poll=lambda: 0), identity=None)
    host = Host(sys.executable, os.getcwd(), tmp_path / 'state', worker_factory=worker)
    row = host.dispatch({'op': 'create', 'request_id': 'r1', 'request': {'workspace': str(project), 'choice': choice()}})
    saved = host.registry.data['sessions'][row['id']]
    return SimpleNamespace(host=host, project=project, started=started, row=row, saved=saved)


@pytest.mark.parametrize('state', ['stopped', 'recoverable'])
def test_a_conversation_from_before_a_restart_is_recovered(service, state):
    """Stopped by the owner, or left "recoverable" because the machine went down under it: both start again."""
    saved = service.saved
    now = saved['device']
    service.host.registry.update(saved, state=state, session_id='20261130-234355-abcdef12', worker_identity=None)
    old_id = as_before_the_restart(saved, now - 1)
    again = service.host.dispatch({'op': 'recover', 'request_id': 'r2', 'id': saved['id'],
                                   'generation': saved['generation']})
    assert again['generation'] == service.row['generation'] + 1 and again['state'] == 'starting'
    assert service.started[-1]['workspace'] == str(service.project.resolve())
    assert service.started[-1]['env']['DREAM_WORKSPACE_RECOVER_SESSION'] == '20261130-234355-abcdef12'
    # what the row says about the folder is this start's again, and it was saved
    kept = Host(sys.executable, os.getcwd(), service.host.root, worker_factory=lambda *a: None).registry.row(saved['id'])
    assert kept['device'] == now and kept['project_id'] == project_identity(str(service.project))[3] != old_id


def test_the_project_id_does_not_change_with_the_device_number(tmp_path, monkeypatch):
    folder = tmp_path / 'project'
    folder.mkdir()
    first = project_identity(str(folder))
    real = os.stat_result

    class Renumbered:
        """The same folder as the next start of the machine reports it: every field but the device number."""
        def __init__(self, info):
            self._info = info
        st_dev = property(lambda self: self._info.st_dev + 1)
        def __getattr__(self, name):
            return getattr(self._info, name)
    from pathlib import Path
    stat = Path.stat
    monkeypatch.setattr(Path, 'stat', lambda self, **kw: Renumbered(stat(self, **kw)))
    second = project_identity(str(folder))
    assert isinstance(stat(folder), real)
    assert second[1] == first[1] + 1                          # the device number did change
    assert (second[0], second[2], second[3]) == (first[0], first[2], first[3])   # path, inode and project id did not
    row = {'workspace': first[0], 'device': first[1], 'inode': first[2], 'project_id': first[3]}
    validate_project(row)
    assert row['device'] == second[1]


def test_a_folder_that_really_was_replaced_is_still_refused(service):
    saved = service.saved
    service.host.registry.update(saved, state='stopped', worker_identity=None)
    # another folder at the same path: moved away and made again, so the inode is another one
    service.project.rename(service.project.with_name('project-moved'))
    service.project.mkdir()
    assert service.project.stat().st_ino != saved['inode']
    with pytest.raises(ValueError, match='Repository folder was replaced'):
        service.host.dispatch({'op': 'recover', 'request_id': 'r2', 'id': saved['id'], 'generation': saved['generation']})
    assert len(service.started) == 1                           # nothing was started in the wrong folder


def test_a_path_that_now_leads_elsewhere_is_refused(tmp_path):
    real, other = tmp_path / 'real', tmp_path / 'other'
    real.mkdir(); other.mkdir()
    link = tmp_path / 'link'
    link.symlink_to(real)
    workspace, device, inode, ident = project_identity(str(link))
    row = {'workspace': str(link), 'device': device, 'inode': inode, 'project_id': ident}
    with pytest.raises(ValueError, match='Repository folder was replaced'):
        validate_project(row)                                  # a row never holds an unresolved path
    row['workspace'] = workspace
    validate_project(row)
    real.rmdir()
    with pytest.raises((ValueError, OSError)):
        validate_project(row)                                  # the folder is gone


def test_the_app_task_key_is_made_without_the_device_number():
    import inspect
    from dream.tui.app import App
    source = inspect.getsource(App._managed_app_task_conversation)
    assert "{workspace}\\0{inode}" in source and '{device}' not in source
