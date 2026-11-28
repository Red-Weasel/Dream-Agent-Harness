"""Imported originals are private, bounded and excluded from model context by default."""
import os
from pathlib import Path
import pytest
from dream import config
from dream.projects.library import ProjectLibrary
from dream.projects.documents import ProjectDocuments, build_context
from dream.projects.workspace import ProjectError
from dream.projects.sources import ProjectSources, MAX_SOURCE_BYTES


@pytest.fixture
def sources(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path / 'data')
    project = ProjectLibrary().create('Sources', managed_workspace=True)
    return ProjectSources(project['id'])


def test_import_retains_original_and_retry_keeps_owner_edits(sources):
    result = sources.import_file('notes.txt', b'Original source text')
    source, doc = result['source'], result['document']
    assert source['state'] == 'extracted' and not doc['include']
    assert source['document_id'] == doc['id']
    assert build_context(sources.project_id) == ''
    blob = sources.root / (source['id'] + '.blob')
    assert blob.read_bytes() == b'Original source text'
    assert blob.stat().st_mode & 0o777 == 0o600
    edited = ProjectDocuments(sources.project_id).save({**doc, 'content':'Owner shortened excerpt', 'include':True, 'expected_sha256':doc['sha256']}, doc['id'])
    retried = sources.import_file('same.txt', b'Original source text')
    assert retried['document']['sha256'] == edited['sha256']
    assert len(sources.list()) == 1
    assert 'Owner shortened excerpt' in build_context(sources.project_id)


@pytest.mark.parametrize('name,data', [('tool.exe',b'MZ'), ('../notes.txt',b'ok'), ('script.py',b'print(1)'), ('notes.txt',b'x'*(MAX_SOURCE_BYTES+1))])
def test_bad_import_rejected_without_stored_source(sources, name, data):
    with pytest.raises(ProjectError):
        sources.import_file(name,data)
    assert sources.list() == []


def test_unreadable_document_visible_and_no_included_context(sources):
    result = sources.import_file('broken.docx',b'not a zip')
    assert result['source']['state'] == 'unreadable'
    assert result['source']['error']
    assert result.get('document') is None
    assert sources.list()[0]['state'] == 'unreadable'
    assert build_context(sources.project_id) == ''


def test_symlink_source_store_is_not_followed(sources, tmp_path):
    outside = tmp_path / 'outside'; outside.mkdir()
    sources.root.parent.mkdir(parents=True)
    sources.root.symlink_to(outside, target_is_directory=True)
    with pytest.raises((OSError,ProjectError)):
        sources.import_file('notes.txt',b'private')
    assert list(outside.iterdir()) == []


def test_recover_reference_publication_after_failure(sources, monkeypatch):
    original = sources.documents.import_reference
    monkeypatch.setattr(sources.documents, 'import_reference', lambda *args: (_ for _ in ()).throw(ProjectError('Injected disk failure')))
    saved = sources.import_file('notes.txt', b'Recoverable source')
    assert saved['source']['document_id'] is None and 'Original saved' in saved['source']['error']
    assert saved['document'] is None
    monkeypatch.setattr(sources.documents, 'import_reference', original)
    recovered = sources.import_file('notes.txt', b'Recoverable source')
    assert recovered['document']['content'] == 'Recoverable source'
    assert not recovered['document']['include']
    assert len(sources.list()) == 1


def test_original_replacement_and_context_budget_fail_closed(sources):
    result = sources.import_file('long.txt', b'x' * 7000)
    doc = result['document']
    with pytest.raises(ProjectError):
        sources.documents.save({**doc, 'include':True, 'expected_sha256':doc['sha256']}, doc['id'])
    blob = sources.root / (result['source']['id']+'.blob')
    blob.write_bytes(b'Changed by another process')
    with pytest.raises(ProjectError, match='changed'):
        sources.import_file('long.txt', b'x' * 7000)
    assert build_context(sources.project_id) == ''


async def test_sources_endpoint_auth_origin_size_and_multipart(sources):
    import httpx
    from types import SimpleNamespace
    from starlette.applications import Starlette
    from dream.gui.project_document_routes import routes
    app = Starlette(routes=routes(SimpleNamespace(_authorized=lambda r: r.headers.get('x-dream-token') == 'test')))
    path = '/api/projects/'+sources.project_id+'/sources'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        assert (await client.get(path)).status_code == 401
        headers = {'x-dream-token':'test'}
        assert (await client.post(path+'?name=a.txt',headers={**headers,'origin':'http://evil'},content=b'hello')).status_code == 403
        assert (await client.post(path+'?name=a.txt',headers=headers,content=b'x'*(MAX_SOURCE_BYTES+1))).status_code == 413
        saved = await client.post(path, headers=headers, files={'file':('a.txt',b'hello','text/plain')})
        assert saved.status_code == 200, saved.text
        assert saved.json()['document']['include'] is False
        assert len((await client.get(path, headers=headers)).json()['sources']) == 1
        assert (await client.post(path+'?name=run.sh',headers=headers,content=b'echo no')).status_code == 400
        missing = '/api/projects/'+'a'*32+'/sources?name=ok.txt'
        assert (await client.post(missing,headers=headers,content=b'hello')).status_code == 400


def test_failed_original_flush_leaves_no_partial_publication(sources, monkeypatch):
    import dream.projects.sources as module
    fsync = module.os.fsync
    def fail(_):
        raise OSError('Injected write durability failure')
    monkeypatch.setattr(module.os, 'fsync', fail)
    with pytest.raises(OSError):
        sources.import_file('notes.txt', b'Retry this original')
    assert not list(sources.root.glob('*.blob'))
    assert not list(sources.root.glob('.original-*'))
    monkeypatch.setattr(module.os, 'fsync', fsync)
    assert sources.import_file('notes.txt', b'Retry this original')['document']['content'] == 'Retry this original'


def test_source_collection_is_project_scoped(sources):
    sources.import_file('notes.txt', b'Only in one project')
    other = ProjectLibrary().create('Other', managed_workspace=True)
    peer = ProjectSources(other['id'])
    assert peer.list() == []
    assert build_context(other['id']) == ''


def test_escape_heavy_text_retains_visible_bounded_partial_source(sources):
    result = sources.import_file('control.txt', b'\x01' * 50_000)
    assert result['source']['state'] == 'partial'
    assert result['source']['extracted_chars'] < 50_000
    assert sources.list()[0]['id'] == result['source']['id']
    assert result['document']['include'] is False
    assert sources.import_file('control.txt', b'\x01' * 50_000)['source']['id'] == result['source']['id']
