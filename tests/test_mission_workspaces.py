import os

import pytest

from dream import mission_workspaces as ws
from dream.missions import MissionConflict, MissionError


def test_snapshot_current_bytes_and_excludes_private_and_special(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'dirty.txt').write_text('uncommitted working bytes')
    (source / '.env').write_text('secret')
    (source / 'data').mkdir()
    (source / 'data' / 'private').write_text('private')
    (source / 'link').symlink_to(source / 'dirty.txt')
    os.mkfifo(source / 'pipe')
    before = ws.scan(source)
    destination = tmp_path / 'copy'
    baseline = ws.snapshot(source, destination, before['source_digest'])
    assert (destination / 'dirty.txt').read_text() == 'uncommitted working bytes'
    assert sorted(p.name for p in destination.iterdir()) == ['dirty.txt']
    assert {p['path'] for p in baseline['skipped']} == {'.env', 'data', 'link', 'pipe'}
    assert ws.review(destination, baseline)['changes'] == []
    (destination / 'dirty.txt').write_text('isolated')
    assert (source / 'dirty.txt').read_text() == 'uncommitted working bytes'


def test_snapshot_refuses_preview_drift_and_oversize(tmp_path, monkeypatch):
    (tmp_path / 'file').write_text('one')
    initial = ws.scan(tmp_path)
    (tmp_path / 'file').write_text('two')
    with pytest.raises(MissionConflict):
        ws.snapshot(tmp_path, tmp_path / 'copy', initial['source_digest'])
    monkeypatch.setattr(ws, 'MAX_FILE_BYTES', 1)
    with pytest.raises(MissionError):
        ws.scan(tmp_path)


def test_reviewed_integration_preserves_backup_and_refuses_divergence(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'a').write_text('original')
    baseline = ws.snapshot(source, tmp_path / 'copy', ws.scan(source)['source_digest'])
    copy = tmp_path / 'copy'
    (copy / 'a').write_text('edited')
    review = ws.review(copy, baseline)
    (source / 'a').write_text('concurrent')
    with pytest.raises(MissionConflict):
        ws.integrate(source, copy, baseline, review['review_sha256'], tmp_path / 'journal', ['a'])
    assert not (tmp_path / 'journal').exists()
    (source / 'a').write_text('original')
    with pytest.raises(MissionError):
        ws.integrate(source, copy, baseline, review['review_sha256'], tmp_path / 'journal', ['other'])
    result = ws.integrate(source, copy, baseline, review['review_sha256'], tmp_path / 'journal', ['a'])
    assert result['status'] == 'integrated'
    assert (source / 'a').read_text() == 'edited'
    assert (tmp_path / 'journal' / '0.backup').read_text() == 'original'


@pytest.mark.parametrize('path', ['../escape', '/absolute', 'x/../escape', '.env', 'data/private', 'x//a', 'x\\a'])
def test_refuses_unsafe_paths(path):
    with pytest.raises(MissionError):
        ws.relative(path)


def test_integration_refuses_symlink_parent(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'folder').mkdir()
    (source / 'folder' / 'a').write_text('original')
    baseline = ws.snapshot(source, tmp_path / 'copy', ws.scan(source)['source_digest'])
    (tmp_path / 'copy' / 'folder' / 'a').write_text('changed')
    review = ws.review(tmp_path / 'copy', baseline)
    (source / 'folder' / 'a').unlink()
    (source / 'folder').rmdir()
    (source / 'folder').symlink_to(tmp_path)
    with pytest.raises(MissionConflict):
        ws.integrate(source, tmp_path / 'copy', baseline, review['review_sha256'], tmp_path / 'journal', ['folder'])


def test_directory_refuses_ancestor_symlink(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'nested').mkdir()
    (tmp_path / 'link').symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        with ws.directory(tmp_path / 'link' / 'nested'):
            pytest.fail('followed ancestor symlink')


def test_archived_review_displays_and_pins_actual_text(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'a').write_text('before\n')
    copied = tmp_path / 'copy'
    baseline = ws.snapshot(source, copied, ws.scan(source)['source_digest'], archive=tmp_path / 'baseline')
    (copied / 'a').write_text('after\n')
    review = ws.review(copied, baseline)
    assert '-before\n+after\n' in review['changes'][0]['diff']
    (copied / 'a').write_text('unreviewed\n')
    with pytest.raises(MissionConflict):
        ws.integrate(source, copied, baseline, review['review_sha256'], tmp_path / 'journal', ['a'])
    assert (source / 'a').read_text() == 'before\n'


@pytest.mark.parametrize('mode', [0o660, 0o775])
def test_integration_preserves_reviewed_modes_despite_umask(tmp_path, mode):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'a').write_text('before')
    (source / 'a').chmod(mode)
    copied = tmp_path / 'copy'
    baseline = ws.snapshot(source, copied, ws.scan(source)['source_digest'])
    (copied / 'a').write_text('after')
    (copied / 'a').chmod(mode)
    review = ws.review(copied, baseline)
    old = os.umask(0o077)
    try:
        ws.integrate(source, copied, baseline, review['review_sha256'], tmp_path / 'journal', ['a'])
    finally:
        os.umask(old)
    assert (source / 'a').stat().st_mode & 0o777 == mode


def test_integration_detects_mode_race_after_baseline_scan(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'a').write_text('before')
    (source / 'a').chmod(0o644)
    copied = tmp_path / 'copy'
    baseline = ws.snapshot(source, copied, ws.scan(source)['source_digest'])
    (copied / 'a').write_text('after')
    review = ws.review(copied, baseline)
    original_scan = ws.scan
    def racing_scan(path):
        result = original_scan(path)
        if path == source:
            (source / 'a').chmod(0o600)
        return result
    monkeypatch.setattr(ws, 'scan', racing_scan)
    with pytest.raises(MissionConflict):
        ws.integrate(source, copied, baseline, review['review_sha256'], tmp_path / 'journal', ['a'])
    assert (source / 'a').read_text() == 'before'
    assert (source / 'a').stat().st_mode & 0o777 == 0o600


def test_empty_directory_and_entry_budgets(tmp_path, monkeypatch):
    for i in range(4):
        (tmp_path / str(i)).mkdir()
    monkeypatch.setattr(ws, 'MAX_DIRS', 2)
    with pytest.raises(MissionError, match='directory limit'):
        ws.scan(tmp_path)
    monkeypatch.setattr(ws, 'MAX_DIRS', 20)
    monkeypatch.setattr(ws, 'MAX_ENTRIES', 2)
    with pytest.raises(MissionError, match='entry limit'):
        ws.scan(tmp_path)


def test_runtime_roots_do_not_exclude_nested_package_source(tmp_path):
    for relative in ['memory/private.txt', 'data/private.txt', 'dream/memory/store.py', 'pkg/data/schema.py', 'pkg/.env']:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(relative)
    observed = ws.scan(tmp_path)
    assert set(observed['files']) == {'dream/memory/store.py', 'pkg/data/schema.py'}
    assert ws.relative('dream/memory/store.py') == ('dream', 'memory', 'store.py')
