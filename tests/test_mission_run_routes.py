"""Execution admission stays owner-authenticated and tied to one workspace/session."""
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from dream.gui.mission_run_routes import routes
from dream.missions import MissionConflict


class Server:
    def __init__(self, workspace):
        self._session = {'workspace': str(workspace), 'session_id': 'fixture-session'}

    def _workspace(self):
        return Path(self._session['workspace'])

    def _authorized(self, request):
        return request.headers.get('x-dream-token') == 'fixture-token'


class Service:
    def __init__(self):
        self.calls = []
        self.after = None

    async def dispatch(self, action, payload, **kwargs):
        kwargs['guard']()
        self.calls.append((action, payload, kwargs['workspace'], kwargs['session_id']))
        if self.after:
            self.after()
        return {'runs': [], 'run_id': 'fixture-run'}


@pytest.fixture
def fixture(tmp_path):
    server, service = Server(tmp_path), Service()
    client = TestClient(Starlette(routes=routes(server, service_factory=lambda: service)))
    client.headers['x-dream-token'] = 'fixture-token'
    return server, service, client, dict(server._session)


def test_reads_never_start_a_worker(fixture):
    _, service, client, identity = fixture
    for action in ('run_list', 'run_status', 'run_review'):
        response = client.get('/api/missions/' + action, params=identity)
        assert response.status_code == 200
        assert response.json()['session_id'] == identity['session_id']
    assert [call[0] for call in service.calls] == ['run_list', 'run_status', 'run_review']
    assert client.get('/api/missions/run_start', params=identity).status_code == 405
    assert len(service.calls) == 3


def test_auth_origin_identity_and_methods_before_service(fixture):
    _, service, client, identity = fixture
    client.headers.pop('x-dream-token')
    assert client.get('/api/missions/run_list', params=identity).status_code == 401
    client.headers['x-dream-token'] = 'fixture-token'
    for headers in ({'origin': 'https://foreign.test'}, {'sec-fetch-site': 'cross-site'},
                    {'sec-fetch-site': 'same-site'}):
        assert client.post('/api/missions/run_start', json=identity, headers=headers).status_code == 403
    assert client.post('/api/missions/run_start', json={**identity, 'workspace': '/other'}).status_code == 409
    assert client.post('/api/missions/run_start', json={**identity, 'session_id': 'other'}).status_code == 409
    assert client.post('/api/missions/run_list', json=identity).status_code == 405
    assert not service.calls


def test_strict_json_and_bounded_body(fixture):
    _, service, client, identity = fixture
    for raw in ('[]', '{}', '{', '{"workspace":1,"workspace":2}', '{"options":NaN}'):
        response = client.post('/api/missions/run_preview', content=raw,
                               headers={'content-type': 'application/json'})
        assert response.status_code == 400
    assert client.post('/api/missions/run_preview', content='x'*131073,
                       headers={'content-type': 'application/json'}).status_code == 413
    assert client.post('/api/missions/run_preview', content='{}').status_code == 400
    assert client.get('/api/missions/run_list', params=[*identity.items(), ('workspace', '/other')]).status_code == 400
    assert not service.calls


def test_mutation_identity_removed_before_service_and_result_stays_scoped(fixture):
    _, service, client, identity = fixture
    payload = {'mission_id': 'fixture', 'request_id': 'fixture-request'}
    response = client.post('/api/missions/run_start', json={**payload, **identity})
    assert response.status_code == 200
    assert service.calls[0][:2] == ('run_start', payload)
    assert response.json()['workspace'] == identity['workspace']


def test_session_switch_during_read_never_discloses_previous_run(fixture):
    server, service, client, identity = fixture
    service.after = lambda: server._session.update(session_id='new-session')
    response = client.get('/api/missions/run_status', params=identity)
    assert response.status_code == 409
    assert 'fixture-run' not in response.text


def test_session_switch_after_start_reports_uncertain_ack_not_old_data(fixture):
    server, service, client, identity = fixture
    service.after = lambda: server._session.update(session_id='new-session')
    response = client.post('/api/missions/run_start', json=identity)
    assert response.status_code == 409
    assert response.json()['accepted'] is True
    assert 'fixture-run' not in response.text


def test_errors_are_bounded_and_do_not_expose_internal_exception(fixture):
    _, service, client, identity = fixture

    async def fail(*args, **kwargs):
        raise OSError('private credential token /private/path')

    service.dispatch = fail
    response = client.get('/api/missions/run_status', params=identity)
    assert response.status_code == 503
    assert 'credential token' not in response.text

    async def conflict(*args, **kwargs):
        raise MissionConflict('The mission changed. Review again.')

    service.dispatch = conflict
    response = client.post('/api/missions/run_start', json=identity)
    assert response.status_code == 409
