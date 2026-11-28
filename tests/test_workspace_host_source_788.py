"""DREAM-788: a conversation created "from" a saved one. The workspace service understood `source_conversation_id`
in a create request before anything used it; bringing a conversation in from Claude Code or Codex now depends on it.
The service itself, in this process, with a stand-in for the conversation process it would start. No model."""
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from dream.workspaces.host import Host

SOURCE = '20261127-090100-2b2c86be'


@pytest.fixture
def service(tmp_path):
    project = tmp_path / 'project'
    project.mkdir()
    started = []
    gone = subprocess.Popen([sys.executable, '-c', 'pass'])
    gone.wait()                                         # a process that has ended: nothing here is running

    def worker(command, workspace, env):
        started.append({'command': list(command), 'workspace': workspace, 'env': dict(env)})
        return SimpleNamespace(proc=SimpleNamespace(pid=gone.pid, poll=lambda: 0), identity=None)
    host = Host(sys.executable, os.getcwd(), tmp_path / 'state', worker_factory=worker)
    return SimpleNamespace(host=host, project=project, started=started)


def choice():
    return {'kind': 'provider', 'provider': 'anthropic', 'model': 'claude-opus-5-5', 'shared_signin': True}


def test_a_conversation_created_from_a_saved_one_starts_from_it_and_an_ordinary_one_from_nothing(service):
    row = service.host.dispatch({'op': 'create', 'request_id': 'r1', 'request': {
        'workspace': str(service.project), 'choice': choice(), 'title': 'Dream Harness Main',
        'source_conversation_id': SOURCE}})
    assert row['title'] == 'Dream Harness Main' and row['workspace'] == str(service.project.resolve())
    first = service.started[-1]
    assert first['env']['DREAM_WORKSPACE_RECOVER_SESSION'] == SOURCE and first['workspace'] == row['workspace']
    plain = service.host.dispatch({'op': 'create', 'request_id': 'r2', 'request': {
        'workspace': str(service.project), 'choice': choice()}})
    assert 'DREAM_WORKSPACE_RECOVER_SESSION' not in service.started[-1]['env'] and plain['title'] == 'New conversation'
    for bad in ('../escape', 'has space', 'x' * 129, '', 7):
        with pytest.raises(ValueError):
            service.host.dispatch({'op': 'create', 'request': {'workspace': str(service.project), 'choice': choice(),
                                                               'source_conversation_id': bad}})


def test_recovering_one_whose_first_start_never_reported_a_session_still_starts_from_the_saved_one(service):
    """Gate 10: it was recovered from nothing, as an empty conversation."""
    row = service.host.dispatch({'op': 'create', 'request_id': 'r1', 'request': {
        'workspace': str(service.project), 'choice': choice(), 'source_conversation_id': SOURCE}})
    saved = service.host.registry.data['sessions'][row['id']]
    assert saved['session_id'] is None
    service.host.registry.update(saved, state='failed', worker_identity=None)
    again = service.host.dispatch({'op': 'recover', 'request_id': 'r3', 'id': row['id'], 'generation': row['generation']})
    assert again['generation'] == row['generation'] + 1
    assert service.started[-1]['env']['DREAM_WORKSPACE_RECOVER_SESSION'] == SOURCE
    # once it has a session of its own, that is what a recovery restores
    saved = service.host.registry.data['sessions'][row['id']]
    service.host.registry.update(saved, state='stopped', session_id='20261128-120000-abcdef12', worker_identity=None)
    service.host.dispatch({'op': 'recover', 'request_id': 'r4', 'id': row['id'], 'generation': again['generation']})
    assert service.started[-1]['env']['DREAM_WORKSPACE_RECOVER_SESSION'] == '20261128-120000-abcdef12'
