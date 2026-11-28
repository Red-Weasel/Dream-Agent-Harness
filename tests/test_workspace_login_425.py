"""Managed conversation envelopes must not block local sign-in commands."""
from unittest.mock import Mock

import pytest
from test_workspace_surfaces_425 import managed, client, prompt


@pytest.mark.asyncio
@pytest.mark.parametrize('scoped', [False, True])
async def test_managed_login_never_queues_generation(managed, scoped):
    managed.server.login_request = Mock(return_value={'id': 'fixture', 'provider': 'codex'})
    body = prompt(managed) if scoped else {'attachments': [], 'delivery': 'queue'}
    body['prompt'] = '/login codex'
    async with client(managed) as http:
        response = await http.post('/api/prompt', json=body)
    assert response.status_code == 200, response.text
    assert response.json()['command'] == 'login'
    managed.server.login_request.assert_called_once_with('codex')
    assert managed.prompts == []


@pytest.mark.asyncio
async def test_managed_login_rejects_stale_scope(managed):
    managed.server.login_request = Mock()
    body = prompt(managed)
    body.update(prompt='/login codex', session_id='previous-backend')
    async with client(managed) as http:
        response = await http.post('/api/prompt', json=body)
    assert response.status_code == 409
    managed.server.login_request.assert_not_called()
    assert managed.prompts == []
