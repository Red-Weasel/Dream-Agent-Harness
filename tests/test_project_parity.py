"""Project organization changes catalog metadata, never original conversation data."""
import json
import os
from pathlib import Path

import pytest
from dream import config
from dream.memory.store import MemoryStore
from dream.projects.library import ProjectLibrary
from dream.projects import ProjectError, StaleRevision


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path / 'data')
    monkeypatch.setattr(config, 'DB_PATH', tmp_path / 'memory.db')
    store = MemoryStore(config.DB_PATH)
    store.start_session('first', 'Original title')
    store.add_turn('first', 'user', 'Find the orange telescope')
    store.start_session('second', 'Other title')
    store.add_turn('second', 'user', 'Peer private information')
    yield ProjectLibrary(), store
    store.close()


def test_managed_project_is_private_and_never_inherits_session(setup):
    library, _ = setup
    project = library.create('Name only', managed_workspace=True)
    path = Path(project['workspace'])
    assert path.is_dir() and path.stat().st_mode & 0o777 == 0o700
    assert project['managed_workspace'] is True and project['session_count'] == 0
    assert project['description'] == '' and not project['favorite'] and not project['archived']
    with pytest.raises(ProjectError):
        library.create('No implicit history', managed_workspace=True, session_id='first')
    with pytest.raises(ProjectError):
        library.create('No integer truth', managed_workspace=1)


def test_legacy_catalog_defaults_and_archived_context_lookup(setup, tmp_path):
    library, _ = setup
    project = library.create('Existing', tmp_path, 'Keep instructions')
    raw = json.loads(library.path.read_text())
    for key in ('description', 'favorite', 'archived', 'managed_workspace', 'session_metadata'):
        raw['projects'][0].pop(key, None)
    library.path.write_text(json.dumps(raw))
    assert library.get(project['id'])['favorite'] is False
    saved = library.update(project['id'], expected_revision=1, archived=True, favorite=True, description='A project')
    assert library.find_workspace(tmp_path)['instructions'] == 'Keep instructions'
    assert saved['archived'] and saved['favorite']
    with pytest.raises(StaleRevision):
        library.update(project['id'], expected_revision=1, archived=False)


def test_metadata_search_and_move_are_scoped_and_atomic(setup):
    library, store = setup
    one = library.create('One', managed_workspace=True)
    two = library.create('Two', managed_workspace=True)
    library.associate(one['id'], 'first')
    library.associate(two['id'], 'second')
    one = library.get(one['id']); two = library.get(two['id'])
    result = library.update_session(one['id'], 'first', expected_revision=one['revision'], title='Renamed', pinned=True)
    assert result['session']['title'] == 'Renamed' and result['session']['pinned']
    assert library.search_sessions(one['id'], 'telescope')['sessions'][0]['id'] == 'first'
    assert library.search_sessions(one['id'], 'private')['sessions'] == []
    with pytest.raises(StaleRevision):
        library.move_session(one['id'], 'first', target_project_id=two['id'], expected_revision=one['revision'], target_expected_revision=two['revision'], confirmed=True)
    assert library.sessions(one['id'])[0]['id'] == 'first'
    moved = library.move_session(one['id'], 'first', target_project_id=two['id'], expected_revision=result['project']['revision'], target_expected_revision=two['revision'], confirmed=True)
    assert library.sessions(one['id']) == []
    assert library.sessions(two['id'])[0]['title'] == 'Renamed'
    with library._database() as db:
        assert db.execute('SELECT title FROM sessions WHERE id=?', ('first',)).fetchone()[0] == 'Original title'
    assert moved['target_project']['revision'] == two['revision'] + 1


@pytest.mark.parametrize('change', [{'pinned':1}, {'archived':'false'}, {'title':'x'*501}, {'mystery':True}])
def test_invalid_metadata_is_not_written(setup, change):
    library, _ = setup
    project = library.create('One', managed_workspace=True)
    library.associate(project['id'], 'first'); project = library.get(project['id'])
    with pytest.raises(ProjectError):
        library.update_session(project['id'], 'first', expected_revision=project['revision'], **change)
    assert library.get(project['id'])['revision'] == project['revision']


def test_managed_symlink_parent_and_failed_save_do_not_delete_existing_data(setup, tmp_path, monkeypatch):
    import dream.projects.library as module
    library, _ = setup
    outside = tmp_path / 'outside'; outside.mkdir()
    config.DATA_DIR.mkdir(parents=True)
    parent = config.DATA_DIR / 'project-workspaces'
    parent.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        library.create('unsafe', managed_workspace=True)
    assert list(outside.iterdir()) == []
    parent.unlink()
    original = module.os.replace
    monkeypatch.setattr(module.os, 'replace', lambda *a, **k: (_ for _ in ()).throw(OSError('save failure')))
    with pytest.raises(OSError):
        library.create('fails', managed_workspace=True)
    assert list(parent.iterdir()) == []
    monkeypatch.setattr(module.os, 'replace', original)
    assert library.create('works', managed_workspace=True)['session_count'] == 0


def test_archive_search_filter_and_multibyte_scan_budget(setup):
    library, store = setup
    project = library.create('One', managed_workspace=True)
    library.associate(project['id'], 'first')
    for _ in range(80):
        store.add_turn('first', 'assistant', '界'*8000)
    result = library.search_sessions(project['id'], 'absent')
    assert result['partial'] is False  # 1.92 MiB scanned, below byte budget
    for _ in range(10):
        store.add_turn('first', 'assistant', '界'*8000)
    assert library.search_sessions(project['id'], 'absent')['partial'] is True
    project = library.get(project['id'])
    library.update_session(project['id'], 'first', expected_revision=project['revision'], archived=True)
    assert library.search_sessions(project['id'], '')['sessions'] == []
    assert library.search_sessions(project['id'], '', archived='only')['sessions'][0]['archived']


def test_search_match_count_and_summary_output_bound(setup):
    library, store = setup
    project = library.create('Many', managed_workspace=True)
    # Populate in one transaction to exercise the real persisted membership limit.
    with library._transaction() as catalog:
        row = catalog['projects'][0]
        for i in range(205):
            sid = 'many-'+str(i)
            store.start_session(sid, 'Matching title')
            store.end_session(sid, 'x'*16000)
            row['sessions'].append(sid)
    result = library.search_sessions(project['id'], 'Matching')
    assert result['partial'] and len(result['sessions']) == 200
    assert all(len(s['summary']) <= 500 for s in result['sessions'])
    listed = library.sessions(project['id'])
    assert len(listed) == 200 and all(len(s['summary']) <= 500 for s in listed)


def test_empty_project_search_does_not_require_a_memory_database(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path / 'data')
    monkeypatch.setattr(config, 'DB_PATH', tmp_path / 'never-created.db')
    library = ProjectLibrary()
    project = library.create('Empty', managed_workspace=True)
    assert library.search_sessions(project['id'], 'anything')['sessions'] == []
    assert not config.DB_PATH.exists()
