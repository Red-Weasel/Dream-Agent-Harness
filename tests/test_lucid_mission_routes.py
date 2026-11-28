"""HTTP identity, authorization and bounded mission mutations without an engine."""
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from dream.gui.mission_routes import routes
from dream.missions import MissionService


class Server:
    def __init__(self, workspace):
        self._session = {'session_id': 'session-one', 'workspace': str(workspace)}

    def _workspace(self):
        return Path(self._session['workspace'])

    def _authorized(self, request):
        return request.headers.get('x-dream-token') == 'fixture'


@pytest.fixture
def setup(tmp_path):
    server = Server(tmp_path / 'workspace')
    db = tmp_path / 'state.sqlite'
    client = TestClient(Starlette(routes=routes(server, lambda _: [], db_path=db)))
    client.headers['x-dream-token'] = 'fixture'
    identity = dict(server._session)
    return server, client, identity, db


def test_routes_create_read_reopen_and_handoff(setup):
    server, client, identity, db = setup
    result = client.post('/api/missions/create', json={**identity, 'title': 'Mission', 'goal': 'Ship'})
    assert result.status_code == 200
    mission = result.json()['mission']
    assert result.json()['session_id'] == identity['session_id']
    listed = client.get('/api/missions/list', params=identity).json()
    assert listed['missions'][0]['id'] == mission['id']
    assert listed['recovery_available']
    request = {**identity, 'mission_id': mission['id'], 'expected_revision': mission['revision']}
    brief = client.post('/api/missions/handoff', json=request)
    assert brief.status_code == 200 and 'starts no work' in brief.json()['text']
    assert MissionService(identity['workspace'], db).detail(mission['id']) == mission
    server._session['session_id'] = 'fresh-session'
    fresh = {**identity, 'session_id': 'fresh-session', 'mission_id': mission['id']}
    assert client.get('/api/missions/detail', params=fresh).json()['mission'] == mission
    assert client.post('/api/missions/update', json=request).status_code == 409


def test_auth_csrf_methods_and_strict_json(setup):
    _, client, identity, _ = setup
    client.headers.pop('x-dream-token')
    assert client.get('/api/missions/list', params=identity).status_code == 401
    client.headers['x-dream-token'] = 'fixture'
    for headers in ({'origin': 'https://evil.test'}, {'sec-fetch-site': 'cross-site'},
                    {'sec-fetch-site': 'same-site'}):
        assert client.post('/api/missions/create', json=identity, headers=headers).status_code == 403
    assert client.get('/api/missions/create', params=identity).status_code == 405
    assert client.post('/api/missions/list', json=identity).status_code == 405
    assert client.get('/api/missions/unknown', params=identity).status_code == 404
    for content in ('[]', '{}', '{"x":1,"x":2}', '{"x":NaN}', '{'):
        result = client.post('/api/missions/create', content=content,
                             headers={'content-type': 'application/json'})
        assert result.status_code == 400
    assert client.post('/api/missions/create', content='x'*40001,
                       headers={'content-type': 'application/json'}).status_code == 413
    assert client.post('/api/missions/create', content='{}').status_code == 400
    assert client.get('/api/missions/list', params=[*identity.items(), ('workspace', 'second')]).status_code == 400


def test_cross_identity_and_stale_write_refused(setup):
    _, client, identity, _ = setup
    mission = client.post('/api/missions/create', json={**identity, 'title': 'A', 'goal': 'B'}).json()['mission']
    base = {**identity, 'mission_id': mission['id'], 'expected_revision': mission['revision'], 'title': 'Changed'}
    assert client.post('/api/missions/update', json={**base, 'workspace': '/different'}).status_code == 409
    assert client.post('/api/missions/update', json=base).status_code == 200
    assert client.post('/api/missions/update', json=base).status_code == 409


def test_session_switch_during_transaction_rolls_back(setup, monkeypatch):
    server, client, identity, db = setup
    original = MissionService._detail
    def switch(self, *args):
        result = original(self, *args)
        server._session['session_id'] = 'new-session'
        return result
    monkeypatch.setattr(MissionService, '_detail', switch)
    result = client.post('/api/missions/create', json={**identity, 'title': 'A', 'goal': 'B'})
    assert result.status_code == 409
    monkeypatch.setattr(MissionService, '_detail', original)
    assert MissionService(identity['workspace'], db).list() == []


def test_switch_during_read_does_not_return_old_data(setup, monkeypatch):
    server, client, identity, _ = setup
    original = MissionService.list
    def switch(self):
        result = original(self)
        server._session['workspace'] = str(Path(identity['workspace']).parent / 'new')
        return result
    monkeypatch.setattr(MissionService, 'list', switch)
    assert client.get('/api/missions/list', params=identity).status_code == 409


def test_storage_failure_has_no_path_details(setup, monkeypatch):
    _, client, identity, _ = setup
    def fail(self):
        raise OSError('private /secrets/path')
    monkeypatch.setattr(MissionService, 'list', fail)
    result = client.get('/api/missions/list', params=identity)
    assert result.status_code == 503
    assert 'secrets' not in result.text


def test_handoff_inspects_recovery_without_dispatch(tmp_path):
    server = Server(tmp_path / 'workspace')
    calls = []
    def recovery(workspace):
        calls.append(workspace)
        return [{'run_id': 'interrupted', 'status': 'stopped', 'ownership': 'free',
                 'continuation': 'needs_reconciliation', 'requires_reconciliation': True}]
    client = TestClient(Starlette(routes=routes(server, recovery, db_path=tmp_path / 'state.sqlite')))
    client.headers['x-dream-token'] = 'fixture'
    identity = dict(server._session)
    mission = client.post('/api/missions/create', json={**identity, 'title': 'A', 'goal': 'B'}).json()['mission']
    result = client.post('/api/missions/handoff', json={**identity, 'mission_id': mission['id'],
                         'expected_revision': mission['revision']})
    assert result.status_code == 200
    assert 'needs_reconciliation' in result.json()['text']
    assert 'not automatically linked' in result.json()['text']
    assert calls == [Path(identity['workspace'])]


def test_recovery_failure_reports_unavailable_without_secret_path(tmp_path):
    server = Server(tmp_path / 'workspace')
    def recovery(workspace):
        raise OSError('private/path')
    client = TestClient(Starlette(routes=routes(server, recovery, db_path=tmp_path / 'state.sqlite')))
    client.headers['x-dream-token'] = 'fixture'
    result = client.get('/api/missions/list', params=server._session)
    assert result.status_code == 200
    assert result.json()['recovery_available'] is False
    assert 'private/path' not in result.text


def test_session_switch_after_commit_reports_saved_without_returning_old_content(setup, monkeypatch):
    server, client, identity, db = setup
    original = MissionService.mutate
    def switch(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        server._session['session_id'] = 'new-session'
        return result
    monkeypatch.setattr(MissionService, 'mutate', switch)
    payload = {**identity, 'title': 'Prior mission content', 'goal': 'B',
               'request_id': 'f1920454-4c26-4c34-a53e-648fc280e098'}
    result = client.post('/api/missions/create', json=payload)
    assert result.status_code == 409
    assert result.json()['saved'] is True
    assert 'Saved in the previous workspace' in result.json()['error']
    assert 'Prior mission content' not in result.text
    assert 'mission' not in result.json()
    assert len(MissionService(identity['workspace'], db).list()) == 1
    monkeypatch.setattr(MissionService, 'mutate', original)
    server._session['session_id'] = identity['session_id']
    retry = client.post('/api/missions/create', json=payload)
    assert retry.status_code == 200
    assert len(MissionService(identity['workspace'], db).list()) == 1


def test_handoff_total_size_bounds_recovery_suffix_without_omitting_mission_context(tmp_path):
    workspace = tmp_path / 'workspace'
    db = tmp_path / 'state.sqlite'
    svc = MissionService(workspace, db)
    mission = svc.mutate('create', {'title': 'Long', 'goal': 'g'*8000,
                                  'acceptance': 'a'*8000, 'decisions': 'd'*8000})
    for number in range(3):
        mission = svc.mutate('task_add', {'mission_id': mission['id'],
                            'expected_revision': mission['revision'], 'title': f'Task {number}',
                            'notes': 'n'*4000, 'deliverable': 'v'*2000})
    def recovery(_):
        return [{key: 'r'*200 for key in ('run_id', 'status', 'ownership', 'continuation',
                                         'requires_reconciliation')} for _ in range(30)]
    server = Server(workspace)
    client = TestClient(Starlette(routes=routes(server, recovery, db_path=db)))
    client.headers['x-dream-token'] = 'fixture'
    result = client.post('/api/missions/handoff', json={**server._session, 'mission_id': mission['id'],
                         'expected_revision': mission['revision']})
    assert result.status_code == 200
    text = result.json()['text']
    assert len(text) < 60000
    assert 'additional recovery records omitted' in text
    for letter in 'gad':
        assert letter*8000 in text
