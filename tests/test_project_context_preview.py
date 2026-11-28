"""The Projects preview reports the same saved project layer ordinary turns receive."""
import httpx
import pytest
from starlette.applications import Starlette

from dream import config
from dream.gui.project_routes import routes
from dream.projects.documents import ProjectDocuments
from dream.projects.library import ProjectLibrary
from dream.projects.workspace import ProjectWorkspace
from test_project_workspace_routes import Server


@pytest.fixture
def preview(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path / 'private')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    project = ProjectLibrary().create('Current project', str(workspace), 'Use accessible controls.')
    ProjectDocuments(project['id']).save({'title': 'Decision', 'content': 'Keep references project-scoped.', 'include': True})
    ProjectDocuments(project['id']).save({'title': 'Unselected', 'content': 'UNSELECTED_REFERENCE', 'include': False})
    other = tmp_path / 'other'
    other.mkdir()
    unrelated = ProjectLibrary().create('Other', str(other), 'OTHER_PROJECT_INSTRUCTION')
    ProjectDocuments(unrelated['id']).save({'title': 'Private', 'content': 'OTHER_PROJECT_REFERENCE', 'include': True})
    app = Starlette(routes=routes(Server(workspace)))
    return app, workspace


async def test_preview_contains_saved_instructions_selected_notes_and_pins_only(preview):
    app, workspace = preview
    ProjectWorkspace(workspace).pin(kind='constraint', text='Keep keyboard support.', expected_revision=0)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture', headers={'X-Dream-Token': 'fixture'}) as client:
        response = await client.post('/api/project/context', json={})
    assert response.status_code == 200
    data = response.json()
    assert 'Use accessible controls.' in data['text']
    assert 'Keep references project-scoped.' in data['text']
    assert 'Keep keyboard support.' in data['text']
    assert 'UNSELECTED_REFERENCE' not in data['text']
    assert 'OTHER_PROJECT_INSTRUCTION' not in data['text']
    assert 'OTHER_PROJECT_REFERENCE' not in data['text']
    assert 'Current project instructions' in data['names']
    assert len(data['text']) <= data['max_chars']


async def test_changed_pin_warning_does_not_hide_saved_project_context(preview):
    app, workspace = preview
    source = workspace / 'reference.txt'
    source.write_text('Pinned original.')
    ProjectWorkspace(workspace).pin(kind='file', path='reference.txt', expected_revision=0)
    source.write_text('CHANGED_UNAPPROVED_REFERENCE')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture', headers={'X-Dream-Token': 'fixture'}) as client:
        data = (await client.get('/api/project/context')).json()
    assert 'Use accessible controls.' in data['text']
    assert 'CHANGED_UNAPPROVED_REFERENCE' not in data['text']
    assert any('Changed file excluded' in warning for warning in data['warnings'])


async def test_preview_keeps_auth_and_origin_boundaries(preview):
    app, _ = preview
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture') as client:
        assert (await client.get('/api/project/context')).status_code == 401
        client.headers['X-Dream-Token'] = 'fixture'
        assert (await client.post('/api/project/context', headers={'Origin': 'https://other.test'}, json={})).status_code == 403
