"""Owner, exact-origin, request shape and conversation fences for evaluations."""
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette

from dream.gui.evaluation_routes import routes


class Service:
    def __init__(self):
        self.calls = []
        self.after = None

    async def dispatch(self, action, payload, **kwargs):
        kwargs['guard']()
        self.calls.append((action, payload))
        if self.after:
            self.after()
        return {'ok': True}


class Server:
    def __init__(self, workspace):
        self._session = {'workspace': str(workspace), 'session_id': 'fixture'}
        self._evaluations = Service()

    def _workspace(self):
        return Path(self._session['workspace'])

    def _authorized(self, request):
        return request.headers.get('x-dream-token') == 'fixture-token'


@pytest.mark.asyncio
async def test_owner_origin_identity_duplicates_and_content_type(tmp_path):
    server = Server(tmp_path)
    identity = server._session.copy()
    app = Starlette(routes=routes(server))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver') as client:
        assert (await client.get('/api/evaluations/catalog', params=identity)).status_code == 401
        client.headers['x-dream-token'] = 'fixture-token'
        assert (await client.get('/api/evaluations/catalog', params=identity, headers={'origin': 'https://other'})).status_code == 403
        assert (await client.get('/api/evaluations/catalog', params=identity, headers={'sec-fetch-site': 'cross-site'})).status_code == 403
        assert (await client.get('/api/evaluations/catalog', params={'workspace': str(tmp_path)})).status_code == 400
        assert (await client.get('/api/evaluations/catalog', params={**identity, 'session_id': 'other'})).status_code == 409
        assert (await client.get('/api/evaluations/catalog', params=list(identity.items()) + [('session_id', 'duplicate')])).status_code == 400
        assert (await client.post('/api/evaluations/preview', content='{}')).status_code == 400
        assert (await client.post('/api/evaluations/preview', content='{"a":1,"a":2}', headers={'content-type': 'application/json'})).status_code == 400
        assert (await client.post('/api/evaluations/preview', content='{"a":NaN}', headers={'content-type': 'application/json'})).status_code == 400
        assert (await client.post('/api/evaluations/preview', content='x' * 131073, headers={'content-type': 'application/json'})).status_code == 413
        assert not server._evaluations.calls
        response = await client.get('/api/evaluations/catalog', params=identity)
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        assert response.json()['session_id'] == 'fixture'
        assert len(server._evaluations.calls) == 1
        assert (await client.post('/api/evaluations/catalog', json=identity)).status_code == 405
        assert (await client.get('/api/evaluations/start', params=identity)).status_code == 405


@pytest.mark.asyncio
async def test_post_acceptance_session_change_and_before_dispatch_fence(tmp_path):
    server = Server(tmp_path)
    app = Starlette(routes=routes(server))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver',
                                headers={'x-dream-token': 'fixture-token'}) as client:
        server._evaluations.after = lambda: server._session.update(session_id='new')
        response = await client.post('/api/evaluations/start', json=server._session.copy())
        assert response.status_code == 409 and response.json()['accepted'] is True
        async def stale(*args, **kwargs):
            server._session['session_id'] = 'changed-before'
            kwargs['guard']()
            raise AssertionError('unreachable')
        server._evaluations.dispatch = stale
        response = await client.post('/api/evaluations/start', json=server._session.copy())
        assert response.status_code == 409 and not response.json().get('accepted')


@pytest.mark.asyncio
async def test_training_source_rejects_absolute_hidden_and_symlink(tmp_path):
    from dream.evaluations import EvaluationsService
    server = Server(tmp_path)
    server._evaluations = EvaluationsService(tmp_path / 'state')
    (tmp_path / 'alias.jsonl').symlink_to('/etc/passwd')
    app = Starlette(routes=routes(server))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver',
                                    headers={'x-dream-token': 'fixture-token'}) as client:
            for path in ('/etc/passwd', '../metrics.jsonl', '.private/metrics.jsonl', 'alias.jsonl'):
                result = await client.post('/api/evaluations/preview', json={**server._session,
                    'suite_id': 'training-log', 'source': {'path': path}})
                assert result.status_code in {400, 503}
                assert 'root:' not in result.text
            assert not server._evaluations.tasks
    finally:
        await server._evaluations.close()
