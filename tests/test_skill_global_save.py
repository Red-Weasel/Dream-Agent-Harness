"""Explicit global edits use real disposable catalog files, never owner skills."""
import hashlib
import os
import pytest
from dream import config
from dream.skills import editor
from test_skill_editor import body


@pytest.fixture
def package(tmp_path, monkeypatch):
    root = tmp_path / 'external'
    path = root / 'example'
    path.mkdir(parents=True)
    (path / 'SKILL.md').write_text(body())
    (path / 'SKILL.md').chmod(0o640)
    monkeypatch.setenv('DREAM_SKILL_DIRS', str(root))
    return path


def test_global_updates_selected_original_preserves_mode_and_bundle(package):
    (package / 'notes.md').write_text('Keep this support file.')
    old = editor.read('example')
    assert old['save_modes'] == ['global', 'personal']
    assert old['save_mode'] == 'personal'
    text = body(text='Read [notes](notes.md). Updated.')
    saved = editor.save('example', text, old['sha256'], 'global')
    assert package.joinpath('SKILL.md').read_text() == text
    assert saved['sha256'] == hashlib.sha256(text.encode()).hexdigest()
    assert not saved['managed']
    assert package.joinpath('SKILL.md').stat().st_mode & 0o777 == 0o640
    assert package.joinpath('notes.md').read_text() == 'Keep this support file.'
    assert not (config.DATA_DIR / 'skills/example').exists()
    assert not list(package.glob('.draft-*'))


def test_global_stale_revision_refused(package):
    old = editor.read('example')
    package.joinpath('SKILL.md').write_text(body(text='External edit.'))
    with pytest.raises(editor.Conflict):
        editor.save('example', body(text='My draft.'), old['sha256'], 'global')
    assert 'External edit.' in package.joinpath('SKILL.md').read_text()


def test_global_manifest_symlink_refused(package, tmp_path):
    old = editor.read('example')
    other = tmp_path / 'other.md'
    other.write_text(body())
    package.joinpath('SKILL.md').unlink()
    package.joinpath('SKILL.md').symlink_to(other)
    with pytest.raises((ValueError, OSError)):
        editor.save('example', body(text='Changed.'), old['sha256'], 'global')
    assert other.read_text() == body()


def test_global_readonly_not_offered_or_written(package):
    old = editor.read('example')
    package.joinpath('SKILL.md').chmod(0o440)
    assert editor.read('example')['save_modes'] == ['personal']
    with pytest.raises(ValueError):
        editor.save('example', body(text='Changed.'), old['sha256'], 'global')
    assert package.joinpath('SKILL.md').read_text() == body()


def test_unknown_destination_and_managed_global_refused(package):
    old = editor.read('example')
    with pytest.raises(ValueError):
        editor.save('example', body(), old['sha256'], 'arbitrary')
    saved = editor.save('example', body(text='Personal.'), old['sha256'], 'personal')
    assert saved['save_modes'] == ['personal']
    with pytest.raises(ValueError):
        editor.save('example', body(text='Changed.'), saved['sha256'], 'global')


def test_global_atomic_replacement_during_read_preserves_newer_file(package, monkeypatch):
    old = editor.read('example')
    original_read = editor._bytes_at
    calls = 0
    def replacing_read(fd, name, limit):
        nonlocal calls
        value = original_read(fd, name, limit)
        calls += 1
        # save first reads for its general revision check; second is the
        # descriptor-relative global save's own check.
        if calls == 2:
            newer = package / 'replacement.md'
            newer.write_text(body(text='Newer external edit.'))
            os.replace(newer, package / 'SKILL.md')
        return value
    monkeypatch.setattr(editor, '_bytes_at', replacing_read)
    with pytest.raises(editor.Conflict):
        editor.save('example', body(text='Stale editor draft.'), old['sha256'], 'global')
    assert 'Newer external edit.' in (package / 'SKILL.md').read_text()
    assert not list(package.glob('.draft-*'))
